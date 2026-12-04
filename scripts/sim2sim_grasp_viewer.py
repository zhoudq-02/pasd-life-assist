"""Sim2sim with visualization: MuJoCo viewer (arm + rod + grasp motion) + saved camera RGB.

Same loop as sim2sim_grasp.py, but with a real-time MuJoCo viewer so you SEE the PiPER
move to grasp the rod. Run on a machine with a display:

    conda run -n graspnet python scripts/sim2sim_grasp_viewer.py
"""
from __future__ import annotations

import os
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
import mujoco.viewer  # noqa: F401
from PIL import Image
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
    rgb = r.render()
    depth = rd.render()
    R = m.cam_mat0[cam_id].reshape(3, 3).copy()
    t = m.cam_pos[cam_id].copy()
    return rgb, depth, R, t


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")

    rgb, depth, R_cam, t_cam = render_rgbd()
    # 保存相机 RGB 视图，方便看感知输入
    Image.fromarray(rgb).save(str(REPO / "sim_cam_rgb.png"))
    print(f"相机 RGB 已保存到 sim_cam_rgb.png（这是 GraspNet 看到的输入）", flush=True)

    net = GraspNet(input_feature_dim=0, num_view=300, num_angle=12, num_depth=4,
                   cylinder_radius=0.05, hmin=-0.02, hmax_list=[0.01, 0.02, 0.03, 0.04],
                   is_training=False).to(device)
    ckpt = torch.load(CHECKPOINT, map_location=device, weights_only=False)
    net.load_state_dict(ckpt["model_state_dict"])
    net.eval()

    fovy = np.deg2rad(50.0)
    fy = (H / 2.0) / np.tan(fovy / 2.0)
    camera = CameraInfo(W, H, fy, fy, W / 2.0, H / 2.0, scale=1.0)
    cloud = create_point_cloud_from_depth_image(depth, camera, organized=True)
    mask = (depth > 0.05) & (depth < 2.0)
    pts = cloud[mask].astype(np.float32)
    idxs = np.random.choice(len(pts), min(20000, len(pts)), replace=False)
    xyz = torch.from_numpy(pts[idxs][None].astype(np.float32)).to(device)

    with torch.no_grad():
        gg = GraspGroup(pred_decode(net({"point_clouds": xyz}))[0].detach().cpu().numpy())
    gg = gg.nms().sort_by_score()
    if len(gg) == 0:
        print("无抓取", flush=True)
        return
    best = gg[0]
    p_grasp = best.translation
    R_grasp = R_cam @ np.diag([1.0, -1.0, -1.0])
    p_base = R_grasp @ p_grasp + t_cam
    print(f"最佳抓取(基座系) = {p_base.round(3)}  score={best.score:.3f}  width={best.width:.3f}", flush=True)

    from pasd_life.piper_kinematics import PiperKinematics
    kin = PiperKinematics()
    q = kin.ikine(p_base)
    if q is None:
        print("IK 失败", flush=True)
        return
    print(f"PiPER 关节角 (rad) = {[round(x, 3) for x in q]}", flush=True)

    # ---- 可视化执行 ----
    m = mujoco.MjModel.from_xml_path(SCENE)
    d = mujoco.MjData(m)
    d.qpos[:8] = HOME
    mujoco.mj_forward(m, d)
    gripper_act = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, "gripper")
    arm_acts = [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, f"joint{i}") for i in range(1, 7)]
    rod_id = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_BODY, "rod")

    try:
        viewer = mujoco.viewer.launch_passive(m, d)
    except Exception as exc:  # noqa: BLE001
        print(f"无法启动 viewer（需要显示器）: {exc}", file=sys.stderr)
        viewer = None

    def run(n, label):
        for i in range(n):
            mujoco.mj_step(m, d)
            if viewer is not None and i % 5 == 0:
                viewer.sync()
        if label:
            print(f"  [{label}] 杆 z = {d.xpos[rod_id][2]:.3f}", flush=True)

    print("开爪...", flush=True)
    d.ctrl[gripper_act] = 0.035
    run(200, None)
    print("移动到抓取位姿...", flush=True)
    d.qpos[:6] = q
    for i, a in enumerate(arm_acts):
        d.ctrl[a] = q[i]
    run(400, "到位")
    print("夹爪闭合...", flush=True)
    d.ctrl[gripper_act] = max(0.0, min(0.035, best.width / 2.0))
    run(300, "闭合")
    print("抬升...", flush=True)
    d.ctrl[arm_acts[1]] = d.qpos[1] + 0.25
    run(600, "抬升")

    held = float(d.xpos[rod_id][2]) > 0.34
    print(f"\n结果: held = {held}（杆 z = {d.xpos[rod_id][2]:.3f}）", flush=True)

    if viewer is not None:
        try:
            input("\n按回车关闭 viewer...")
        except (EOFError, KeyboardInterrupt):
            pass
    # os._exit 绕过 mujoco viewer 析构时的 segfault（headless / conda run 下必现）
    os._exit(0)


if __name__ == "__main__":
    main()
