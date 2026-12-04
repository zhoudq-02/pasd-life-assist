"""Full sim2sim perception pipeline with visualization: YOLO-World -> SAM -> GraspNet -> PiPER.

Run on a machine with a display (graspnet conda env):
    conda run -n graspnet python scripts/sim2sim_full_viewer.py

Shows the MuJoCo viewer (arm + rod + grasp motion), saves the camera RGB, the YOLO
detection visualisation and the SAM mask, then runs GraspNet -> IK -> execute.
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

# cv_process.py uses relative model paths -> run from the YOLO dir
os.chdir(str(YOLO_DIR))

import mujoco
import mujoco.viewer  # noqa: F401
import cv2
from PIL import Image
from cv_process import detect_objects, choose_model, process_sam_results
from graspnet import GraspNet, pred_decode
from graspnetAPI import GraspGroup
from data_utils import CameraInfo, create_point_cloud_from_depth_image

SCENE = str(REPO / "configs" / "mujoco" / "scene_grasp.xml")
CHECKPOINT = str(YOLO_DIR / "logs" / "log_rs" / "checkpoint-rs.tar")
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
    print(f"device = {device}", flush=True)

    rgb, depth, R_cam, t_cam = render_rgbd()
    Image.fromarray(rgb).save(str(REPO / "sim_cam_rgb.png"))
    print("① RGB-D 渲染完成 -> sim_cam_rgb.png", flush=True)

    # ② YOLO-World 检测
    boxes, vis = detect_objects(rgb, target_class=None)
    Image.fromarray(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)).save(str(REPO / "sim_yolo.png"))
    print(f"② YOLO 检测: {len(boxes)} 个框 -> sim_yolo.png", flush=True)
    for b in boxes[:5]:
        print(f"   {b['cls']}: conf={b['conf']:.2f}", flush=True)

    # ③ SAM 分割（用最高分检测框做 prompt）
    sam_mask = None
    if boxes:
        best = max(boxes, key=lambda x: x["conf"])
        predictor = choose_model()
        predictor.set_image(rgb)
        results = predictor(bboxes=[best["xyxy"]])
        _, sam_mask = process_sam_results(results)
        if sam_mask is not None:
            Image.fromarray(sam_mask).save(str(REPO / "sim_sam_mask.png"))
            print(f"③ SAM 分割完成 (mask {sam_mask.shape}) -> sim_sam_mask.png", flush=True)

    # ④ GraspNet（用 SAM mask 过滤点云；无 mask 时用深度）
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
    depth_ok = (depth > 0.05) & (depth < 2.0)
    mask = depth_ok if sam_mask is None else (depth_ok & (sam_mask > 0))
    pts = cloud[mask].astype(np.float32)
    print(f"④ 点云: {len(pts)} 个点（SAM mask 过滤后）", flush=True)
    idxs = np.random.choice(len(pts), min(20000, len(pts)), replace=False)
    xyz = torch.from_numpy(pts[idxs][None].astype(np.float32)).to(device)

    with torch.no_grad():
        gg = GraspGroup(pred_decode(net({"point_clouds": xyz}))[0].detach().cpu().numpy())
    gg = gg.nms().sort_by_score()
    if len(gg) == 0:
        print("无抓取", flush=True)
        return
    best = gg[0]
    R_grasp = R_cam @ np.diag([1.0, -1.0, -1.0])
    p_base = R_grasp @ best.translation + t_cam
    print(f"⑤ 最佳抓取(基座系) = {p_base.round(3)}  score={best.score:.3f}  width={best.width:.3f}", flush=True)

    # ⑥ IK
    from pasd_life.piper_kinematics import PiperKinematics
    kin = PiperKinematics()
    q = kin.ikine(p_base)
    if q is None:
        print("IK 失败", flush=True)
        return
    print(f"⑥ PiPER 关节角 (rad) = {[round(x, 3) for x in q]}", flush=True)

    # ⑦ 可视化执行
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

    print("⑦ 开爪 -> 移动 -> 夹 -> 抬升...", flush=True)
    d.ctrl[gripper_act] = 0.035
    run(200, None)
    d.qpos[:6] = q
    for i, a in enumerate(arm_acts):
        d.ctrl[a] = q[i]
    run(400, "到位")
    d.ctrl[gripper_act] = max(0.0, min(0.035, best.width / 2.0))
    run(300, "闭合")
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
