"""Draws the banner, social card and posters in docs/images from URDF packages this tool exported.

Not part of the tool. The robots are shaded 3D renders of the exported URDF and its meshes, drawn with
the rasterizer of scripts/render_preview.py; promo.html lays them out and Microsoft Edge (headless)
takes the screenshots. Run from the workspace root:

  .venv\\Scripts\\python.exe docs\\promo\\build.py --solo12 <solo12_description.urdf> --arm <arm.urdf>

--solo12: an export of the Solo12 quadruped of the Open Dynamic Robot Initiative (BSD-3-Clause).
--arm: an export of examples/3_DOF_ARM of ros/solidworks_urdf_exporter (vendor/, MIT).
--only render|shoot runs one half; the renders go to docs/promo/renders/, which is not tracked.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image
from scipy import ndimage

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from render_preview import _rasterize, _simplify  # noqa: E402
from validate_export import origin_matrix, visual_mesh_path  # noqa: E402

RENDERS = HERE / "renders"
IMAGES = ROOT / "docs" / "images"
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
INK = np.array([16, 38, 61]) / 255  # --ink in promo.html, used for the ground shadow.
SUPERSAMPLE = 2

WHITE, NAVY, SLATE, ORANGE = "#eef0f4", "#1f3b5c", "#3d536b", "#f08a3c"
SOLO12_COLORS = {"base_link": WHITE, "SHOULDER": SLATE, "UPPER_LEG": ORANGE, "LOWER_LEG": NAVY}
ARM_COLORS = {"base_link": NAVY, "prox_link": ORANGE, "dist_Link": WHITE, "effector_link": ORANGE}

# Joint angles in radians, and a pitch of the whole robot (about its Y axis) where it leans. Solo12's front
# knees bend backwards and its hind knees forwards, so front (F_) and hind (H_) angles mirror each other.
POSES = {
    "zero": {},
    "crouch": {"F_HFE": 0.55, "F_KFE": -1.1, "H_HFE": -0.55, "H_KFE": 1.1},
    "splay": {"L_HAA": 0.55, "R_HAA": -0.55, "F_HFE": 0.3, "F_KFE": -0.6, "H_HFE": -0.3, "H_KFE": 0.6},
    "trot": {"FL_HFE": -0.45, "FL_KFE": -0.6, "HR_HFE": 0.2, "HR_KFE": 0.7, "FR_HFE": 0.25, "HL_HFE": -0.25},
    "sit": {"H_HFE": -0.6, "H_KFE": 1.25, "F_HFE": -0.25, "pitch": -0.32},
    "bow": {"F_HFE": 0.75, "F_KFE": -1.5, "pitch": 0.22},
}
ARM_POSES = {
    "reach": {"prox_joint": 0.6, "dist_joint": -0.3},
    "lift": {"prox_joint": 0.2, "dist_joint": -0.9},
}


def hex_rgb(value: str) -> np.ndarray:
    return np.array([int(value[i:i + 2], 16) for i in (1, 3, 5)]) / 255


def rotation(axis, angle: float) -> np.ndarray:
    axis = np.asarray(axis, float) / np.linalg.norm(axis)
    x, y, z = axis
    k = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    matrix = np.eye(4)
    matrix[:3, :3] = np.eye(3) + np.sin(angle) * k + (1 - np.cos(angle)) * k @ k
    return matrix


def joint_angle(name: str, pose: dict) -> float:
    """The most specific key of pose that names this joint: FL_HFE, then F_HFE (front legs), L_HFE (left legs), HFE."""
    leg, _, kind = name.partition("_")
    for key in (name, f"{leg[:1]}_{kind}", f"{leg[1:]}_{kind}", kind):
        if key in pose:
            return pose[key]
    return 0.0


def link_frames(root, pose: dict) -> dict[str, np.ndarray]:
    """World frame of every Link with the pose's joint angles applied."""
    joints = {}
    for joint in root.findall("joint"):
        axis = joint.find("axis")
        motion = np.eye(4)
        if joint.attrib["type"] in ("revolute", "continuous") and axis is not None:
            motion = rotation([float(v) for v in axis.attrib["xyz"].split()], joint_angle(joint.attrib["name"], pose))
        joints[joint.find("child").attrib["link"]] = (joint.find("parent").attrib["link"], origin_matrix(joint.find("origin")) @ motion)
    frames = {}

    def frame(name):
        if name not in frames:
            parent = joints.get(name)
            frames[name] = rotation([0, 1, 0], pose.get("pitch", 0.0)) if parent is None else frame(parent[0]) @ parent[1]
        return frames[name]

    for link in root.findall("link"):
        frame(link.attrib["name"])
    return frames


def scene(urdf_path: Path, pose: dict, colors: dict) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
    root = ET.parse(urdf_path).getroot()
    package = urdf_path.parent.parent
    frames = link_frames(root, pose)
    parts = []
    for link in root.findall("link"):
        target = visual_mesh_path(link, package)
        if target is None:
            continue
        mesh = trimesh.load_mesh(target, process=False)
        transform = frames[link.attrib["name"]] @ origin_matrix(link.find("visual/origin"))
        color = next(hex_rgb(value) for key, value in colors.items() if key in link.attrib["name"])
        parts.append((mesh.vertices @ transform[:3, :3].T + transform[:3, 3], np.asarray(mesh.faces), color))
    return parts


def render(parts, path: Path, long_side: int, azimuth: float, elevation: float, fov: float = 22.0) -> None:
    """Shaded perspective render with outlines, crevice shading and a soft ground shadow; transparent PNG."""
    stacked = np.vstack([p[0] for p in parts])
    ground = stacked[:, 2].min()
    centre = (stacked.min(axis=0) + stacked.max(axis=0)) / 2
    radius = float(np.linalg.norm(stacked - centre, axis=1).max())
    a, e = np.radians(azimuth), np.radians(elevation)
    back = np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)])  # From the target to the eye.
    distance = radius / np.sin(np.radians(fov) / 2)
    eye = centre + distance * back
    forward = -back
    right = np.cross(forward, [0, 0, 1.0])
    right /= np.linalg.norm(right)
    up = np.cross(right, forward)

    def project(points):
        local = (points - eye) @ np.column_stack([right, up, forward])
        return np.column_stack([local[:, 0] / local[:, 2], -local[:, 1] / local[:, 2], -local[:, 2]])

    flat = stacked.copy()
    flat[:, 2] = ground
    corners = np.vstack([project(stacked)[:, :2], project(flat)[:, :2]])
    low, high = corners.min(axis=0), corners.max(axis=0)
    pixels = long_side * SUPERSAMPLE
    scale = pixels / float((high - low).max())
    pad = int(0.06 * pixels)
    width, height = (np.ceil((high - low) * scale) + 2 * pad).astype(int)
    cell = (distance - radius) / scale * 0.8  # World size of a pixel at the nearest point.

    def to_pixels(points):
        projected = project(points)
        projected[:, :2] = (projected[:, :2] - low) * scale + pad
        return projected

    key = -0.45 * right + 0.75 * up - 0.5 * forward
    fill = 0.8 * right + 0.1 * up - 0.5 * forward
    key, fill = key / np.linalg.norm(key), fill / np.linalg.norm(fill)
    half = key - forward
    half /= np.linalg.norm(half)
    points, triangles, shades, colors, offset = [], [], [], [], 0
    for vertices, faces, color in parts:
        vertices, faces = _simplify(vertices, faces, cell)
        if len(faces) == 0:
            continue
        normal = np.cross(vertices[faces[:, 1]] - vertices[faces[:, 0]], vertices[faces[:, 2]] - vertices[faces[:, 0]])
        normal /= np.maximum(np.linalg.norm(normal, axis=1, keepdims=True), 1e-12)
        view = eye - vertices[faces].mean(axis=1)
        view /= np.linalg.norm(view, axis=1, keepdims=True)
        facing = np.einsum("ij,ij->i", normal, view)
        normal[facing < 0] *= -1  # Two-sided: STL winding is not trusted.
        facing = np.abs(facing)
        light = 0.34 + 0.12 * (normal[:, 2] + 1) / 2 + 0.62 * np.clip(normal @ key, 0, None) + 0.22 * np.clip(normal @ fill, 0, None)
        shine = 0.28 * np.clip(normal @ half, 0, None) ** 36 + 0.10 * (1 - facing) ** 3
        colors.append(np.clip(color * light[:, None] + shine[:, None], 0, 1))
        points.append(to_pixels(vertices))
        triangles.append(faces + offset)
        offset += len(vertices)
    shade_ids = np.arange(sum(len(t) for t in triangles), dtype=float)
    part_ids = np.concatenate([np.full(len(t), i) for i, t in enumerate(triangles)])
    triangle, owner, depth = _rasterize(np.vstack(points), np.vstack(triangles), shade_ids, part_ids, width, height)
    filled = owner >= 0
    picture = np.zeros((height, width, 3))
    picture[filled] = np.vstack(colors)[triangle[filled].astype(np.int64)]

    # Crevices: darken pixels that lie behind the average depth of their neighbourhood.
    near = np.where(filled, depth, depth[filled].min())
    behind = ndimage.gaussian_filter(near, 0.012 * pixels) - near
    picture[filled] *= 1 - 0.45 * np.clip(behind[filled] / (0.04 * radius), 0, 1)[:, None]
    # Outlines where one Link meets another, the background, or a step in depth.
    edge = np.zeros_like(filled)
    edge[:, 1:] |= owner[:, 1:] != owner[:, :-1]
    edge[1:, :] |= owner[1:, :] != owner[:-1, :]
    step = 0.03 * radius
    edge[:, 1:] |= filled[:, 1:] & filled[:, :-1] & (np.abs(near[:, 1:] - near[:, :-1]) > step)
    edge[1:, :] |= filled[1:, :] & filled[:-1, :] & (np.abs(near[1:, :] - near[:-1, :]) > step)
    edge = ndimage.binary_dilation(edge, iterations=SUPERSAMPLE - 1) if SUPERSAMPLE > 1 else edge
    picture[edge & filled] *= 0.42

    # Ground shadow: the robot pressed flat onto the floor, blurred.
    shadow_points = np.vstack([to_pixels(np.column_stack([v[:, :2], np.full(len(v), ground)])) for v, _, _ in parts])
    shadow_faces = np.vstack([f + o for f, o in zip([p[1] for p in parts], np.cumsum([0] + [len(p[0]) for p in parts[:-1]]))])
    shadow_faces = shadow_faces[:: max(1, len(shadow_faces) // 400_000)]
    _, cast, _ = _rasterize(shadow_points, shadow_faces, np.zeros(len(shadow_faces)), np.zeros(len(shadow_faces)), width, height)
    solid = ndimage.gaussian_filter((cast >= 0).astype(float), 0.016 * pixels) > 0.2  # Close the holes.
    shadow = ndimage.gaussian_filter(solid.astype(float), 0.02 * pixels) * 0.30
    shadow += ndimage.gaussian_filter(solid.astype(float), 0.005 * pixels) * 0.10

    alpha = np.where(filled, 1.0, np.clip(shadow, 0, 1))
    rgb = np.where(filled[..., None], picture, INK)
    premultiplied = np.dstack([rgb * alpha[..., None], alpha])
    h, w = height // SUPERSAMPLE * SUPERSAMPLE, width // SUPERSAMPLE * SUPERSAMPLE
    small = premultiplied[:h, :w].reshape(h // SUPERSAMPLE, SUPERSAMPLE, w // SUPERSAMPLE, SUPERSAMPLE, 4).mean(axis=(1, 3))
    out_alpha = small[..., 3:]
    out = np.dstack([small[..., :3] / np.maximum(out_alpha, 1e-6), out_alpha])
    rows, cols = np.nonzero(out[..., 3] > 0.01)
    out = out[max(rows.min() - 4, 0):rows.max() + 5, max(cols.min() - 4, 0):cols.max() + 5]
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray((np.clip(out, 0, 1) * 255 + 0.5).astype(np.uint8), "RGBA").save(path, optimize=True)
    print(f"{path.name}: {out.shape[1]} x {out.shape[0]}")


def render_all(solo12: Path, arm: Path) -> None:
    render(scene(solo12, POSES["trot"], SOLO12_COLORS), RENDERS / "solo12-hero.png", 2200, azimuth=-38, elevation=16)
    render(scene(solo12, POSES["trot"], SOLO12_COLORS), RENDERS / "solo12-side.png", 2400, azimuth=-62, elevation=12)
    render(scene(arm, ARM_POSES["reach"], ARM_COLORS), RENDERS / "arm-reach.png", 1400, azimuth=-55, elevation=18)
    render(scene(arm, ARM_POSES["lift"], ARM_COLORS), RENDERS / "arm-lift.png", 1000, azimuth=-55, elevation=18)
    for name, pose in POSES.items():
        render(scene(solo12, pose, SOLO12_COLORS), RENDERS / f"pose-{name}.png", 520, azimuth=-38, elevation=16)


CARDS = {
    "hero": (2400, 1080, ""),
    "social": (1280, 640, ""),
    "poster-en": (1536, 2048, "en"),
    "poster-zh": (1536, 2048, "zh"),
    "poster-ja": (1536, 2048, "ja"),
}


def shoot() -> None:
    IMAGES.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as profile:
        for name, (width, height, lang) in CARDS.items():
            card = name.split("-")[0]
            url = (HERE / "promo.html").as_uri() + f"?card={card}" + (f"&lang={lang}" if lang else "")
            target = IMAGES / f"{name}.png"
            subprocess.run([str(EDGE), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                            f"--user-data-dir={profile}", f"--window-size={width},{height}", "--virtual-time-budget=8000",
                            f"--screenshot={target}", url], check=True, capture_output=True, timeout=120)
            with Image.open(target) as image:
                size = image.size
                image.convert("RGB").save(target, optimize=True)
            print(f"{target.name}: {size[0]} x {size[1]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--solo12", type=Path)
    parser.add_argument("--arm", type=Path)
    parser.add_argument("--only", choices=["render", "shoot"])
    arguments = parser.parse_args()
    if arguments.only != "shoot":
        if not (arguments.solo12 and arguments.arm):
            parser.error("--solo12 and --arm are needed to render")
        render_all(arguments.solo12.resolve(), arguments.arm.resolve())
    if arguments.only != "render":
        shoot()
