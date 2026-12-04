"""PiPER 版完整感知抓取流水线：YOLO-World -> SAM -> GraspNet -> PiPER 抓取执行。

等价于 YOLO_World-SAM-GraspNet/main_yoloWorld_sam.py，但机械臂换成 PiPER：
  - 场景/MJCF：configs/mujoco/scene_grasp.xml（PiPER 臂 + 桌面 + 杆 + 俯视相机）
  - 运动学：PiperKinematics（FK + 数值 IK），替代 UR5 的 roboticstoolbox DH 解析 IK
  - 执行：PiperGraspEnv 直接关节控制，替代 UR5 的 8 段轨迹规划

运行（带显示器，graspnet 环境）：
    conda run -n graspnet python scripts/main_piper_sam.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import torch

REPO = Path(__file__).resolve().parents[1]
YOLO_DIR = REPO / "YOLO_World-SAM-GraspNet"
BASE = YOLO_DIR / "graspnet-baseline"
sys.path.append(str(BASE / "models"))
sys.path.append(str(BASE / "dataset"))
sys.path.append(str(BASE / "utils"))
sys.path.append(str(REPO / "src"))
sys.path.append(str(YOLO_DIR))
os.chdir(str(YOLO_DIR))

import mujoco
import mujoco.viewer  # noqa: F401
import cv2
from PIL import Image
from cv_process import detect_objects, choose_model, process_sam_results
from graspnet import GraspNet, pred_decode
from graspnetAPI import GraspGroup
from data_utils import CameraInfo, create_point_cloud_from_depth_image

from pasd_life.piper_kinematics import PiperKinematics
from pasd_life.piper_grasp_env import PiperGraspEnv

CHECKPOINT = str(YOLO_DIR / "logs" / "log_rs" / "checkpoint-rs.tar")
W, H, FOVY = 640, 480, 50.0
HOME = [0.0, 1.57, -1.3485, 0.0, 0.0, 0.0]


def generate_grasp(end_points, cloud_pts, device):
    """GraspNet -> collision -> NMS -> 垂直方向筛选 -> 最佳抓取 (translation, rotation, width)."""
    net = GraspNet(input_feature_dim=0, num_view=300, num_angle=12, num_depth=4,
                   cylinder_radius=0.05, hmin=-0.02, hmax_list=[0.01, 0.02, 0.03, 0.04],
                   is_training=False).to(device)
    ckpt = torch.load(CHECKPOINT, map_location=device, weights_only=False)
    net.load_state_dict(ckpt["model_state_dict"])
    net.eval()

    with torch.no_grad():
        gg = GraspGroup(pred_decode(net(end_points))[0].detach().cpu().numpy())
    from collision_detector import ModelFreeCollisionDetector
    mfcdetector = ModelFreeCollisionDetector(cloud_pts, voxel_size=0.01)
    gg = gg[~mfcdetector.detect(gg, approach_dist=0.05, collision_thresh=0.01)]
    gg = gg.nms().sort_by_score()

    vertical = np.array([0, 0, 1])
    angle_threshold = np.deg2rad(30)
    filtered = [g for g in gg
                if np.arccos(np.clip(np.dot(g.rotation_matrix[:, 0], vertical), -1, 1)) < angle_threshold]
    if not filtered:
        filtered = list(gg)
    filtered.sort(key=lambda g: g.score, reverse=True)
    best = filtered[0]
    return best.translation, best.rotation_matrix, best.width


def execute_grasp(env, T_grasp_world, width):
    """PiPER 抓取执行：IK -> 移动到抓取位姿 -> 夹 -> 提 -> 回 home。"""
    q = env._kin.ikine(T_grasp_world)
    if q is None:
        print("IK 失败（抓取位姿不可达）", flush=True)
        return False
    m, d = env._model, env._data
    gripper_act, arm_acts, rod_id = env._gripper_act, env._arm_acts, env._rod

    def run(n, label=None):
        for i in range(n):
            mujoco.mj_step(m, d)
            if env.viewer is not None and i % 5 == 0:
                env.viewer.sync()
        if label:
            print(f"  [{label}] 杆 z = {d.xpos[rod_id][2]:.3f}", flush=True)

    print("① 开爪...", flush=True)
    d.ctrl[gripper_act] = 0.035
    run(200)
    print("② 移动到抓取位姿...", flush=True)
    d.qpos[:6] = q
    for i, a in enumerate(arm_acts):
        d.ctrl[a] = q[i]
    run(400, "到位")
    print("③ 夹爪闭合...", flush=True)
    d.ctrl[gripper_act] = max(0.0, min(0.035, width / 2.0))
    run(300, "闭合")
    print("④ 提起...", flush=True)
    d.ctrl[arm_acts[1]] = d.qpos[1] + 0.3
    run(600, "提起")
    print("⑤ 回 home...", flush=True)
    d.qpos[:6] = HOME
    for i, a in enumerate(arm_acts):
        d.ctrl[a] = HOME[i]
    run(500, "回位")
    return float(d.xpos[rod_id][2]) > 0.34


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"device = {device}", flush=True)

    env = PiperGraspEnv()
    env.reset()
    m, d = env._model, env._data

    # 相机 -> 基座变换（从场景读）
    cam_id = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_CAMERA, "grasp_cam")
    R_cam = m.cam_mat0[cam_id].reshape(3, 3).copy()
    t_cam = m.cam_pos[cam_id].copy()
    R_grasp = R_cam @ np.diag([1.0, -1.0, -1.0])

    try:
        env.viewer = mujoco.viewer.launch_passive(m, d)
    except Exception:
        env.viewer = None

    # 渲染 RGB-D
    r = mujoco.Renderer(m, H, W)
    rd = mujoco.Renderer(m, H, W)
    rd.enable_depth_rendering()
    r.update_scene(d, camera=cam_id)
    rd.update_scene(d, camera=cam_id)
    rgb = r.render()
    depth = rd.render()
    Image.fromarray(rgb).save(str(REPO / "sim_cam_rgb.png"))
    print("RGB-D 渲染完成 -> sim_cam_rgb.png", flush=True)

    # YOLO 检测
    boxes, vis = detect_objects(rgb, target_class=None)
    Image.fromarray(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)).save(str(REPO / "sim_yolo.png"))
    print(f"YOLO 检测: {len(boxes)} 个框", flush=True)

    # SAM 分割
    sam_mask = None
    if boxes:
        best_box = max(boxes, key=lambda x: x["conf"])
        predictor = choose_model()
        predictor.set_image(rgb)
        _, sam_mask = process_sam_results(predictor(bboxes=[best_box["xyxy"]]))
        if sam_mask is not None:
            Image.fromarray(sam_mask).save(str(REPO / "sim_sam_mask.png"))
    print(f"SAM 分割: mask={None if sam_mask is None else sam_mask.shape}", flush=True)

    # 点云（SAM mask 过滤）
    fy = (H / 2.0) / np.tan(np.deg2rad(FOVY) / 2.0)
    camera = CameraInfo(W, H, fy, fy, W / 2.0, H / 2.0, scale=1.0)
    cloud = create_point_cloud_from_depth_image(depth, camera, organized=True)
    depth_ok = (depth > 0.05) & (depth < 2.0)
    mask = depth_ok if sam_mask is None else (depth_ok & (sam_mask > 0))
    pts = cloud[mask].astype(np.float32)
    idxs = np.random.choice(len(pts), min(20000, len(pts)), replace=False)
    xyz = torch.from_numpy(pts[idxs][None].astype(np.float32)).to(device)
    end_points = {"point_clouds": xyz}

    # GraspNet
    trans, rot, width = generate_grasp(end_points, pts, device)
    T_grasp_world = R_grasp @ trans + t_cam
    print(f"最佳抓取(基座系) = {T_grasp_world.round(3)}  width={width:.3f}", flush=True)

    # 执行抓取
    held = execute_grasp(env, T_grasp_world, width)
    print(f"\n结果: held = {held}", flush=True)

    if env.viewer is not None:
        try:
            input("\n按回车关闭 viewer...")
        except (EOFError, KeyboardInterrupt):
            pass
    # os._exit 绕过 mujoco viewer 析构时的 segfault（headless / conda run 下必现）
    os._exit(0)


if __name__ == "__main__":
    main()
