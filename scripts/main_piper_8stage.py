"""PiPER 版 8 段轨迹抓取：YOLO+SAM+GraspNet 检测 -> 8 段轨迹(预抓取/接近/抓/提/平移/放/抬/回位)。

等价于 YOLO_World-SAM-GraspNet/main_yoloWorld_sam.py，但：
  - 机械臂 = PiPER（Piper 类，继承 manipulator_grasp 的 Robot 基类，FK/IK 用 PiperKinematics）
  - 场景 = configs/mujoco/scene_piper_orig.xml（原场景桌面+水果+相机，换 PiPER 臂）
  - 8 段轨迹规划框架原样保留（JointParameter / LinePositionParameter / OneAttitudeParameter / ...）

运行（graspnet 环境，带显示器）：
    conda run -n graspnet python scripts/main_piper_8stage.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np
import torch
import spatialmath as sm
from spatialmath import SE3, SO3

REPO = Path(__file__).resolve().parents[1]
YOLO_DIR = REPO / "YOLO_World-SAM-GraspNet"
BASE = YOLO_DIR / "graspnet-baseline"
MANIP = YOLO_DIR / "manipulator_grasp"
sys.path.append(str(BASE / "models"))
sys.path.append(str(BASE / "dataset"))
sys.path.append(str(BASE / "utils"))
sys.path.append(str(REPO / "src"))
sys.path.append(str(YOLO_DIR))
sys.path.append(str(MANIP))
os.chdir(str(YOLO_DIR))

import mujoco
import mujoco.viewer  # noqa: F401
import cv2
from PIL import Image
from cv_process import detect_objects, choose_model, process_sam_results
from graspnet import GraspNet, pred_decode
from graspnetAPI import GraspGroup
from data_utils import CameraInfo, create_point_cloud_from_depth_image

from pasd_life.piper_robot import Piper
from manipulator_grasp.arm.motion_planning import *

CHECKPOINT = str(YOLO_DIR / "logs" / "log_rs" / "checkpoint-rs.tar")
SCENE = str(REPO / "configs" / "mujoco" / "scene_piper_orig.xml")
W, H = 640, 480
PIPER_BASE = np.array([0.8, 0.6, 0.745])  # 原 UR5 基座位置
HOME = np.array([0.0, 1.57, -1.3485, 0.0, 0.0, 0.0])


def load_scene():
    m = mujoco.MjModel.from_xml_path(SCENE)
    d = mujoco.MjData(m)
    d.qpos[:6] = HOME
    mujoco.mj_forward(m, d)
    return m, d


def render(m, d, cam_name="cam"):
    cam_id = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_CAMERA, cam_name)
    r = mujoco.Renderer(m, H, W)
    rd = mujoco.Renderer(m, H, W)
    rd.enable_depth_rendering()
    r.update_scene(d, camera=cam_id)
    rd.update_scene(d, camera=cam_id)
    return r.render(), rd.render()


def color_bbox(rgb, target_class):
    """合成场景颜色检测：红=apple、黄=banana、品红=box。返回 xyxy bbox 或 None。"""
    r = rgb[:, :, 0].astype(int)
    g = rgb[:, :, 1].astype(int)
    b = rgb[:, :, 2].astype(int)
    key = (target_class or '').lower()
    color_map = {
        'apple': (r > 100) & (g < 70) & (b < 70),
        'banana': (r > 120) & (g > 90) & (b < 70),
        'box': (r > 100) & (b > 100) & (g < 70),
    }
    mask = color_map.get(key)
    if mask is None or int(mask.sum()) == 0:
        return None
    ys, xs = np.where(mask)
    return [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]


def detect_grasp(rgb, depth, device, target_class=None):
    """YOLO + SAM + GraspNet -> (translation, rotation_matrix, width)。"""
    boxes, vis = detect_objects(rgb, target_class=target_class)
    Image.fromarray(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)).save(str(REPO / "sim_yolo.png"))
    print(f"YOLO 检测（目标={target_class or '自动'}）: {len(boxes)} 个框 -> sim_yolo.png", flush=True)
    if boxes:
        bbox = max(boxes, key=lambda x: x["conf"])["xyxy"]
    elif target_class:
        # YOLO 认不出合成水果，回退到颜色检测（合成场景颜色固定，可靠）
        bbox = color_bbox(rgb, target_class)
        if bbox is None:
            print(f"颜色也未找到 '{target_class}'，退出", flush=True)
            return None
        print(f"颜色检测到 '{target_class}'，bbox={bbox}", flush=True)
    else:
        print("未检测到任何物体，退出", flush=True)
        return None
    sam_mask = None
    predictor = choose_model()
    predictor.set_image(rgb)
    _, sam_mask = process_sam_results(predictor(bboxes=[bbox]))
    if sam_mask is not None:
        Image.fromarray(sam_mask).save(str(REPO / "sim_sam_mask.png"))

    fovy = np.pi / 4
    fy = (H / 2.0) / np.tan(fovy / 2.0)
    camera = CameraInfo(W, H, fy, fy, W / 2.0, H / 2.0, scale=1.0)
    cloud = create_point_cloud_from_depth_image(depth, camera, organized=True)
    depth_ok = (depth > 0.05) & (depth < 3.0)
    mask = depth_ok if sam_mask is None else (depth_ok & (sam_mask > 0))
    pts = cloud[mask].astype(np.float32)
    idxs = np.random.choice(len(pts), min(3000, len(pts)), replace=False)
    xyz = torch.from_numpy(pts[idxs][None].astype(np.float32)).to(device)

    net = GraspNet(input_feature_dim=0, num_view=300, num_angle=12, num_depth=4,
                   cylinder_radius=0.05, hmin=-0.02, hmax_list=[0.01, 0.02, 0.03, 0.04],
                   is_training=False).to(device)
    ckpt = torch.load(CHECKPOINT, map_location=device, weights_only=False)
    net.load_state_dict(ckpt["model_state_dict"])
    net.eval()
    with torch.no_grad():
        gg = GraspGroup(pred_decode(net({"point_clouds": xyz}))[0].detach().cpu().numpy())
    gg = gg.nms().sort_by_score()
    if len(gg) == 0:
        return None
    g = gg[0]
    return g.translation, g.rotation_matrix, g.width


def execute_8stage(env, robot, T_wo):
    """8 段轨迹：预抓取 -> 接近 -> 抓 -> 提 -> 平移 -> 放 -> 抬 -> 回位。"""
    q0 = robot.get_joint()
    q1 = HOME.copy()  # 预抓取位姿 = PiPER home
    action = np.zeros(7)

    def run_planner(planners, time_array):
        total = np.sum(time_array)
        n = round(total / 0.002) + 1
        cum = np.cumsum(time_array)
        for t in np.linspace(0.0, total, n):
            for j in range(len(cum)):
                if t == 0.0:
                    break
                if t <= cum[j]:
                    p = planners[j - 1].interpolate(t - cum[j - 1])
                    if isinstance(p, np.ndarray):
                        robot.move_joint(p)
                    else:
                        robot.move_cartesian(p)
                    action[:6] = robot.get_joint()
                    env.step(action)
                    break

    # 1. 预抓取（关节空间）
    t1 = 1
    p1 = TrajectoryPlanner(TrajectoryParameter(JointParameter(q0, q1), QuinticVelocityParameter(t1)))
    run_planner([p1], [0.0, t1])

    # 2. 接近（笛卡尔）
    t2 = 1
    T1 = robot.get_cartesian()
    T2 = T_wo * sm.SE3(-0.1, 0.0, 0.0)
    p2 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T1.t, T2.t), OneAttitudeParameter(SO3(T1.R), SO3(T2.R))),
        QuinticVelocityParameter(t2)))
    run_planner([p2], [0.0, t2])

    # 3. 抓取
    t3 = 1
    T3 = T_wo
    p3 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T2.t, T3.t), OneAttitudeParameter(SO3(T2.R), SO3(T3.R))),
        QuinticVelocityParameter(t3)))
    run_planner([p3], [0.0, t3])
    for _ in range(500):
        action[-1] = min(action[-1] + 0.2, 255)
        env.step(action)

    # 4. 提起
    t4 = 1
    T4 = sm.SE3.Trans(0.0, 0.0, 0.06) * T3
    p4 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T3.t, T4.t), OneAttitudeParameter(SO3(T3.R), SO3(T4.R))),
        QuinticVelocityParameter(t4)))
    run_planner([p4], [0.0, t4])

    # 5. 平移（到放置区）
    t5 = 1
    T5 = sm.SE3.Trans(1.2, 0.9, T4.t[2]) * sm.SE3(SO3(T4.R))
    p5 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T4.t, T5.t), OneAttitudeParameter(SO3(T4.R), SO3(T5.R))),
        QuinticVelocityParameter(t5)))
    run_planner([p5], [0.0, t5])

    # 6. 放置（下降 + 松爪）
    t6 = 1
    T6 = sm.SE3.Trans(0.0, 0.0, -0.05) * T5
    p6 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T5.t, T6.t), OneAttitudeParameter(SO3(T5.R), SO3(T6.R))),
        QuinticVelocityParameter(t6)))
    run_planner([p6], [0.0, t6])
    for _ in range(500):
        action[-1] = max(action[-1] - 0.2, 0)
        env.step(action)

    # 7. 抬起
    t7 = 1
    T7 = sm.SE3.Trans(0.0, 0.0, 0.05) * T6
    p7 = TrajectoryPlanner(TrajectoryParameter(
        CartesianParameter(LinePositionParameter(T6.t, T7.t), OneAttitudeParameter(SO3(T6.R), SO3(T7.R))),
        QuinticVelocityParameter(t7)))
    run_planner([p7], [0.0, t7])

    # 8. 回 home
    t8 = 1
    q8 = robot.get_joint()
    p8 = TrajectoryPlanner(TrajectoryParameter(JointParameter(q8, q0), QuinticVelocityParameter(t8)))
    run_planner([p8], [0.0, t8])


def main() -> None:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    m, d = load_scene()
    # 让水果自由落体到桌面
    for _ in range(1000):
        mujoco.mj_step(m, d)

    robot = Piper()
    robot.set_base(PIPER_BASE)
    robot.set_joint(HOME)

    arm_acts = [mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, f"joint{i}") for i in range(1, 7)]
    gripper_act = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_ACTUATOR, "gripper")
    grasp_site = mujoco.mj_name2id(m, mujoco.mjtObj.mjOBJ_SITE, "grasp_site")

    # ① 先出 MuJoCo 实时画面
    try:
        viewer = mujoco.viewer.launch_passive(m, d)
    except Exception:
        viewer = None
    print("① MuJoCo 实时画面已打开（看机械臂和水果）", flush=True)

    # ② 渲染 RGB-D
    rgb, depth = render(m, d)
    Image.fromarray(rgb).save(str(REPO / "sim_cam_rgb.png"))
    print("② 相机 RGB 已保存 -> sim_cam_rgb.png", flush=True)

    # ③ 选取物体
    try:
        target_class = input("③ 要抓取哪个物体？(apple/banana/box，直接回车=自动): ").strip() or None
    except EOFError:
        target_class = None

    # ④ YOLO + SAM + GraspNet（含可视化：sim_yolo.png / sim_sam_mask.png）
    grasp = detect_grasp(rgb, depth, device, target_class)
    if grasp is None:
        print("无抓取", flush=True)
        os._exit(0)
    trans, rot, width = grasp

    # 相机 -> 世界变换
    n_wc = np.array([0.0, -1.0, 0.0])
    o_wc = np.array([-1.0, 0.0, -0.5])
    t_wc = np.array([0.85, 0.8, 1.6])
    T_wc = sm.SE3.Trans(t_wc) * sm.SE3(sm.SO3.TwoVectors(x=n_wc, y=o_wc))
    R = np.asarray(rot, dtype=float)
    T_co = sm.SE3.Trans(np.asarray(trans, dtype=float)) * sm.SE3(sm.SO3.TwoVectors(x=R[:, 0], y=R[:, 1]))
    T_wo = T_wc * T_co
    print(f"⑤ 最佳抓取(世界) = {T_wo.t.round(3)}  width={width:.3f}", flush=True)

    # ⑥ 在 MuJoCo 里标记 GraspNet 预测抓取位姿（红色小球）
    d.site_xpos[grasp_site] = T_wo.t
    mujoco.mj_forward(m, d)
    if viewer is not None:
        viewer.sync()
    print("⑥ GraspNet 抓取位姿已用红色小球标记在场景中", flush=True)

    # ⑦ 执行 8 段轨迹
    env = type("Env", (), {})()
    env.mj_model, env.mj_data = m, d
    env.robot = robot

    def step(action):
        d.ctrl[arm_acts] = action[:6]
        d.ctrl[gripper_act] = (255 - action[6]) / 255.0 * 0.035  # 0=open(ctrl 0.035) .. 255=closed(ctrl 0)
        mujoco.mj_step(m, d)
        if viewer is not None:
            viewer.sync()

    env.step = step

    execute_8stage(env, robot, T_wo)
    print("\n⑦ 8 段轨迹执行完成", flush=True)

    if viewer is not None:
        try:
            input("\n按回车关闭 viewer...")
        except (EOFError, KeyboardInterrupt):
            pass
    # os._exit 绕过 mujoco viewer 析构时的 segfault
    os._exit(0)


if __name__ == "__main__":
    main()
