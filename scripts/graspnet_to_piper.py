"""GraspNet (GPU) -> PiPER grasp pose: full perception-to-action bridge.

Run on the GPU machine (graspnet conda env):
    conda run -n graspnet python scripts/graspnet_to_piper.py

Steps:
  1. GraspNet inference (CUDA) on the example RGB-D -> grasp poses.
  2. NMS + sort -> best grasp (translation, rotation, score, width).
  3. Camera->robot transform (hand-eye calibration placeholder) -> robot-frame pose.
  4. PiperKinematics.ikine -> 6 joint angles.

TODO: fill in the camera->robot transform from handeye_calib (not shipped here), and
port the collision detector to open3d >= 0.20 (its voxel_down_sample API changed).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from graspnetAPI import GraspGroup

REPO = Path(__file__).resolve().parents[1]
YOLO_DIR = REPO / "YOLO_World-SAM-GraspNet"
BASE = YOLO_DIR / "graspnet-baseline"
sys.path.append(str(BASE / "models"))
sys.path.append(str(BASE / "dataset"))
sys.path.append(str(BASE / "utils"))
sys.path.append(str(REPO / "src"))

from graspnet import GraspNet, pred_decode
from collision_detector import ModelFreeCollisionDetector
from data_utils import CameraInfo, create_point_cloud_from_depth_image

CHECKPOINT = str(YOLO_DIR / "logs" / "log_rs" / "checkpoint-rs.tar")
DATA_DIR = str(YOLO_DIR / "graspnet_All" / "example")
DEPTH_INTR = {"ppx": 319.304, "ppy": 236.915, "fx": 387.897, "fy": 387.897}
DEPTH_FACTOR = 1000.0


def load_net(device: torch.device):
    net = GraspNet(input_feature_dim=0, num_view=300, num_angle=12, num_depth=4,
                   cylinder_radius=0.05, hmin=-0.02, hmax_list=[0.01, 0.02, 0.03, 0.04],
                   is_training=False)
    net.to(device)
    ckpt = torch.load(CHECKPOINT, map_location=device, weights_only=False)
    net.load_state_dict(ckpt["model_state_dict"])
    net.eval()
    return net


def make_end_points(device: torch.device, num_point: int = 20000):
    color = np.array(Image.open(f"{DATA_DIR}/color.png"), dtype=np.float32) / 255.0
    depth = np.array(Image.open(f"{DATA_DIR}/depth.png"))
    mask = np.array(Image.open(f"{DATA_DIR}/mask1.png"))
    camera = CameraInfo(1280, 720, DEPTH_INTR["fx"], DEPTH_INTR["fy"],
                        DEPTH_INTR["ppx"], DEPTH_INTR["ppy"], DEPTH_FACTOR)
    cloud = create_point_cloud_from_depth_image(depth, camera, organized=True)
    masked = mask & (depth > 0)
    cloud_masked = cloud[masked]
    if len(cloud_masked) >= num_point:
        idxs = np.random.choice(len(cloud_masked), num_point, replace=False)
    else:
        idxs = np.arange(len(cloud_masked))
    xyz = torch.from_numpy(cloud_masked[idxs][np.newaxis].astype(np.float32)).to(device)
    return {"point_clouds": xyz}, cloud_masked.astype(np.float32)


def collision_filter(gg: GraspGroup, scene_points: np.ndarray,
                     voxel_size: float = 0.01, collision_thresh: float = 0.01) -> GraspGroup:
    """Remove grasps that collide with the scene (scene_points is a numpy (N,3) array)."""
    mfcdetector = ModelFreeCollisionDetector(scene_points, voxel_size=voxel_size)
    collision_mask = mfcdetector.detect(gg, approach_dist=0.05, collision_thresh=collision_thresh)
    return gg[~collision_mask]


def best_grasp(net: torch.device, end_points: dict, scene_points=None):
    """Return the best grasp as (translation, rotation_matrix, score, width)."""
    with torch.no_grad():
        end_points = net(end_points)
        grasp_preds = pred_decode(end_points)
    gg = GraspGroup(grasp_preds[0].detach().cpu().numpy())
    if scene_points is not None:
        gg = collision_filter(gg, scene_points)
    gg = gg.nms()
    gg = gg.sort_by_score()
    if len(gg) == 0:
        return None
    g = gg[0]
    return g.translation, g.rotation_matrix, float(g.score), float(g.width)


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"device = {device}", flush=True)

    net = load_net(device)
    end_points, scene_pts = make_end_points(device)
    with torch.no_grad():
        raw = pred_decode(net(end_points))
    print(f"GraspNet 推理: 原始抓取数 = {len(raw[0])}", flush=True)

    grasp = best_grasp(net, end_points, scene_pts)
    if grasp is None:
        print("无抓取位姿", flush=True)
        return
    translation, rotation, score, width = grasp
    print(f"\n最佳抓取: pos={translation.round(3)}  score={score:.4f}  width={width:.4f}", flush=True)

    # 3. camera -> robot transform (hand-eye calibration PLACEHOLDER).
    #    GraspNet 输出在相机系，落到 PiPER 需要手眼标定矩阵。这里用单位阵占位。
    cam_T_robot = np.eye(4)  # TODO: 用 handeye_calib 的标定结果替换
    pos_cam = np.array([*translation, 1.0])
    pos_robot = (cam_T_robot @ pos_cam)[:3]

    # 4. IK -> 关节角
    try:
        from pasd_life.piper_kinematics import PiperKinematics
        kin = PiperKinematics()
        q = kin.ikine(pos_robot)
        if q is None:
            print(f"IK 失败（目标 {pos_robot.round(3)} 不可达）", flush=True)
        else:
            print(f"PiPER 关节角 (rad): {[round(x, 3) for x in q]}", flush=True)
    except Exception as exc:  # noqa: BLE001 — mujoco/model 不可用时跳过
        print(f"PiPER IK 跳过: {exc}", flush=True)


if __name__ == "__main__":
    main()
