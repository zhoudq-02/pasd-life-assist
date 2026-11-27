"""Sim2sim closed loop: MuJoCo PiPER render RGB-D -> GraspNet -> IK -> execute -> check.

Runs entirely in simulation (no real robot). The MuJoCo world == the robot base frame,
so the camera pose read from the model gives the camera->base transform directly.

Run in the graspnet conda env (has mujoco + torch + open3d + graspnetAPI):
    conda run -n graspnet python scripts/sim2sim_grasp.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import torch

REPO = Path(__file__).resolve().parents[1]
BASE = REPO / "YOLO_World-SAM-GraspNet" / "graspnet-baseline"
sys.path.append(str(BASE / "models"))
sys.path.append(str(BASE / "dataset"))
sys.path.append(str(BASE / "utils"))
sys.path.append(str(REPO / "src"))

import mujoco
from graspnet import GraspNet, pred_decode
from graspnetAPI import GraspGroup
from data_utils import CameraInfo, create_point_cloud_from_depth_image

SCENE = str(REPO / "configs" / "mujoco" / "scene_grasp.xml")
CHECKPOINT = str(REPO / "YOLO_World-SAM-GraspNet" / "logs" / "log_rs" / "checkpoint-rs.tar")
HOME = [0.0, 1.57, -1.3485, 0.0, 0.0, 0.0, 0.0, 0.0]
W, H = 640, 480


def render_rgbd():
    m = mujoco.MjModel.from_xml_path(SCENE)
    d = mujoco.MjData(m)
    d.qpos[:8] = HOME
    mujoco.mj_forward(m, d)
    cam_id = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_CAMERA, "grasp_cam")
    r = mujoco.Renderer(m, H, W)
    rd = mujoco.Renderer(m, H, W)
    rd.enable_depth_rendering()
    r.update_scene(d, camera=cam_id)
    rd.update_scene(d, camera=cam_id)
    rgb = r.render()          # (H, W, 3) uint8
    depth = rd.render()       # (H, W) float32, metres
    # camera -> base (== world) transform
    R = m.cam_mat0[cam_id].reshape(3, 3).copy()
    t = m.cam_pos[cam_id].copy()
    return rgb, depth, R, t


def intrinsics(fovy_deg=50.0):
    fovy = np.deg2rad(fovy_deg)
    fy = (H / 2.0) / np.tan(fovy / 2.0)
    fx = fy  # square pixels
    return CameraInfo(W, H, fx, fy, W / 2.0, H / 2.0, scale=1.0)


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"device = {device}", flush=True)

    rgb, depth, R_cam, t_cam = render_rgbd()
    print(f"RGB-D 渲染完成: rgb {rgb.shape}, depth {depth.shape}, "
          f"depth 范围 [{depth.min():.3f}, {depth.max():.3f}] m", flush=True)
    print(f"相机->基座: t={t_cam.round(3)}  R={R_cam.round(2).tolist()}", flush=True)

    # GraspNet
    net = GraspNet(input_feature_dim=0, num_view=300, num_angle=12, num_depth=4,
                   cylinder_radius=0.05, hmin=-0.02, hmax_list=[0.01, 0.02, 0.03, 0.04],
                   is_training=False).to(device)
    ckpt = torch.load(CHECKPOINT, map_location=device, weights_only=False)
    net.load_state_dict(ckpt["model_state_dict"])
    net.eval()

    camera = intrinsics()
    cloud = create_point_cloud_from_depth_image(depth, camera, organized=True)
    mask = (depth > 0.05) & (depth < 2.0)  # 排除远平面背景(60m)
    pts = cloud[mask].astype(np.float32)
    idxs = np.random.choice(len(pts), min(20000, len(pts)), replace=False)
    xyz = torch.from_numpy(pts[idxs][None].astype(np.float32)).to(device)

    with torch.no_grad():
        gg = GraspGroup(pred_decode(net({"point_clouds": xyz}))[0].detach().cpu().numpy())
    gg = gg.nms().sort_by_score()
    print(f"GraspNet: {len(gg)} 个抓取（NMS+排序后）", flush=True)
    if len(gg) == 0:
        print("无抓取", flush=True)
        return

    best = gg[0]
    p_grasp = best.translation  # GraspNet 相机系（X右 Y下 Z前）
    # GraspNet 光学约定 -> 基座系：先翻转 Y/Z 到 MuJoCo 相机约定，再乘相机->世界
    R_grasp = R_cam @ np.diag([1.0, -1.0, -1.0])
    p_base = R_grasp @ p_grasp + t_cam
    print(f"最佳抓取(相机系) = {p_grasp.round(3)}  score={best.score:.3f}  width={best.width:.3f}", flush=True)
    print(f"最佳抓取(基座系) = {p_base.round(3)}", flush=True)

    # IK
    from pasd_life.piper_kinematics import PiperKinematics
    kin = PiperKinematics()
    q = kin.ikine(p_base)
    if q is None:
        print("IK 失败（目标不可达）", flush=True)
        return
    print(f"PiPER 关节角 (rad) = {[round(x, 3) for x in q]}", flush=True)

    # 执行：设关节角 -> 夹爪闭合 -> 抬升 -> 判杆是否被持住
    m = mujoco.MjModel.from_xml_path(SCENE)
    d = mujoco.MjData(m)
    d.qpos[:8] = HOME
    mujoco.mj_forward(m, d)
    gripper_act = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, "gripper")
    arm_acts = [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, f"joint{i}") for i in range(1, 7)]
    rod_id = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, "rod")
    # 开爪 -> 移到抓取位姿 -> 夹 -> 抬
    d.ctrl[gripper_act] = 0.035
    for _ in range(200):
        mujoco.mj_step(m, d)
    d.qpos[:6] = q
    for i, a in enumerate(arm_acts):
        d.ctrl[a] = q[i]
    for _ in range(300):
        mujoco.mj_step(m, d)
    d.ctrl[gripper_act] = max(0.0, min(0.035, best.width / 2.0))
    for _ in range(300):
        mujoco.mj_step(m, d)
    d.ctrl[arm_acts[1]] = d.qpos[1] + 0.25
    for _ in range(500):
        mujoco.mj_step(m, d)
    held = float(d.xpos[rod_id][2]) > 0.34
    print(f"执行后杆 z = {d.xpos[rod_id][2]:.3f}  held = {held}", flush=True)


if __name__ == "__main__":
    main()
