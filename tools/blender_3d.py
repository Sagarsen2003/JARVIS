"""Blender 3D Scene Generator & Auto-Launcher (tools/blender_3d.py) for J.A.R.V.I.S."""

from __future__ import annotations

import logging
import os
from model_routing import configured_gemini_key
import re
import shutil
import subprocess
import time
import winreg
from pathlib import Path
from typing import Any, Optional

from command_runtime import CommandCancelled, CommandTimeout, checkpoint, network_call, remaining_timeout, current_context

try:
    from google import genai
    from google.genai import types
except Exception:  # pragma: no cover
    genai = None

from process_runner import run_process

logger = logging.getLogger("jarvis.blender")

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


def get_blender_projects_dir() -> Path:
    """Return Desktop\\Blender_Projects directory, creating it if needed."""
    desktop = Path.home() / "Desktop"
    if not desktop.exists():
        od = Path.home() / "OneDrive" / "Desktop"
        if od.exists():
            desktop = od
    proj_dir = desktop / "Blender_Projects"
    proj_dir.mkdir(parents=True, exist_ok=True)
    return proj_dir


def find_blender_executable() -> Optional[str]:
    """Auto-detect blender.exe across .env override, PATH, standard drives, and Windows Registry."""
    env_path = os.getenv("BLENDER_EXECUTABLE", "").strip().strip('"')
    if env_path and Path(env_path).is_file():
        return str(Path(env_path).resolve())

    in_path = shutil.which("blender")
    if in_path and Path(in_path).is_file():
        return str(Path(in_path).resolve())

    candidates: list[Path] = []
    search_roots = [
        Path(r"D:\Blender"),
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Blender Foundation",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Blender Foundation",
        Path(r"D:\Program Files\Blender Foundation"),
        Path(r"C:\Program Files (x86)\Steam\steamapps\common\Blender"),
    ]
    for root in search_roots:
        if not root.exists():
            continue
        direct = root / "blender.exe"
        if direct.is_file():
            candidates.append(direct)
        for found in root.glob("*/blender.exe"):
            if found.is_file():
                candidates.append(found)

    # Check Windows Registry App Paths & Uninstall keys
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\blender.exe") as key:
                val, _ = winreg.QueryValueEx(key, "")
                if val and Path(str(val).strip('"')).is_file():
                    candidates.append(Path(str(val).strip('"')))
        except OSError:
            pass
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall") as ukey:
                for idx in range(winreg.QueryInfoKey(ukey)[0]):
                    sub = winreg.EnumKey(ukey, idx)
                    try:
                        with winreg.OpenKey(ukey, sub) as appk:
                            dname, _ = winreg.QueryValueEx(appk, "DisplayName")
                            if "blender" in str(dname).lower():
                                try:
                                    loc, _ = winreg.QueryValueEx(appk, "InstallLocation")
                                    exe = Path(str(loc).strip('"')) / "blender.exe"
                                    if exe.is_file():
                                        candidates.append(exe)
                                except OSError:
                                    pass
                    except OSError:
                        continue
        except OSError:
            continue

    if not candidates:
        return None

    # Sort descending so newer Blender version folders win if multiple exist
    unique = sorted({str(c.resolve()) for c in candidates}, reverse=True)
    return unique[0]


def _get_blender_version(blender_exe: str) -> str:
    try:
        proc = run_process(
            [blender_exe, "--version"],
            timeout=5,
        )
        first = (proc.stdout or "").splitlines()[0].strip() if proc.stdout else ""
        return first or "Blender 5.x"
    except Exception:
        return "Blender 5.x"


def _strip_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    m = re.search(r"```(?:python)?\s*\n(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return text


def _fallback_procedural_bpy(output_blend_path: Path, prompt: str) -> str:
    """Fallback clean bpy script if no AI key is configured."""
    safe_out = str(output_blend_path).replace("\\", "\\\\")
    return f'''import bpy
import math

bpy.ops.wm.read_factory_settings(use_empty=True)

# Ground plane
bpy.ops.mesh.primitive_plane_add(size=12, location=(0, 0, 0))
plane = bpy.context.active_object
plane.name = "Stage"

# Central holographic torus core ({prompt[:48]})
bpy.ops.mesh.primitive_torus_add(major_radius=1.4, minor_radius=0.22, location=(0, 0, 1.5))
ring = bpy.context.active_object
ring.name = "Arc_Ring"

mat = bpy.data.materials.new(name="Cyan_Glow")
mat.use_nodes = True
bsdf = mat.node_tree.nodes.get("Principled BSDF")
if bsdf:
    if "Base Color" in bsdf.inputs:
        bsdf.inputs["Base Color"].default_value = (0.0, 0.94, 1.0, 1.0)
    if "Emission Color" in bsdf.inputs:
        bsdf.inputs["Emission Color"].default_value = (0.0, 0.94, 1.0, 1.0)
    if "Emission Strength" in bsdf.inputs:
        bsdf.inputs["Emission Strength"].default_value = 4.0
ring.data.materials.append(mat)

# Lighting & Camera
bpy.ops.object.light_add(type="AREA", location=(4, -4, 6))
light = bpy.context.active_object
light.data.energy = 350

bpy.ops.object.camera_add(location=(5.5, -5.5, 3.8), rotation=(math.radians(66), 0, math.radians(45)))
bpy.context.scene.camera = bpy.context.active_object

bpy.ops.wm.save_as_mainfile(filepath=r"{safe_out}")
'''


def _generate_bpy_via_gemini(prompt: str, output_blend_path: Path, blender_version: str, error_context: str = "") -> str:
    """Generate or repair a Blender Python (bpy) script using Gemini spatial/code routing."""
    context = current_context()
    major = bool(context and context.profile and context.profile.major)
    api_key = configured_gemini_key()
    if not api_key or api_key == "your_gemini_api_key_here" or genai is None:
        if major:
            raise RuntimeError("Blender code generation needs Gemini or an explicit bpy_script. No placeholder scene was built.")
        return _fallback_procedural_bpy(output_blend_path, prompt)

    request_limit = context.profile.request_timeout if context and context.profile else 8
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=int(remaining_timeout(request_limit) * 1000), retry_options=types.HttpRetryOptions(attempts=1)))
    safe_out = str(output_blend_path).replace("\\", "\\\\")
    repair_note = f"\nPrevious run failed with error — fix it cleanly:\n{error_context[:1200]}\n" if error_context else ""

    sys_prompt = (
        f"You are an expert {blender_version} Python (bpy) technical artist. "
        "Return ONLY executable Python code (no markdown explanation) that builds a rich, clean 3D scene "
        "matching the user's description.\n"
        "Strict rules:\n"
        "- Start with: import bpy, math\n"
        "- Clear scene with: bpy.ops.wm.read_factory_settings(use_empty=True)\n"
        "- Blender 4.x/5.x compatibility: NEVER use mesh.calc_normals(), mesh.use_auto_smooth, or bsdf.inputs['Emission']. "
        "Use 'Base Color', 'Roughness', 'Metallic', 'Emission Color', 'Emission Strength' guarded with `if name in bsdf.inputs:`.\n"
        "- Include proper materials, lighting, and a camera aimed at the subject.\n"
        f"- End with: bpy.ops.wm.save_as_mainfile(filepath=r\"{safe_out}\")\n"
        f"{repair_note}"
    )

    models = [
        os.getenv("GEMINI_SPATIAL_MODEL", "gemini-robotics-er-2-preview").strip() or "gemini-robotics-er-2-preview",
        os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.6-flash").strip() or "gemini-3.6-flash",
        os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
    ]
    try:
        for model in models:
            checkpoint()
            try:
                resp = network_call(client.models.generate_content, timeout=request_limit,
                    model=model,
                    contents=f"{sys_prompt}\n\n3D Scene Request: {prompt}",
                )
                code = _strip_code_fences(resp.text or "")
                if "import bpy" in code:
                    if "save_as_mainfile" not in code:
                        code += f'\n\nbpy.ops.wm.save_as_mainfile(filepath=r"{safe_out}")\n'
                    return code
            except (CommandCancelled, CommandTimeout):
                raise
            except Exception as exc:
                logger.debug("Blender script gen on %s fell through (%s)", model, exc)
    finally:
        client.close()

    if major:
        raise RuntimeError("Blender code generation failed. Provide a bpy_script or retry after the AI service recovers.")
    return _fallback_procedural_bpy(output_blend_path, prompt)


def open_blend_file(blend_path: str) -> dict[str, Any]:
    """Open .blend in Blender."""
    blender_exe = find_blender_executable()
    if not blender_exe:
        return {"ok": False, "error": "Could not locate blender.exe on this Windows PC."}
    target = Path(blend_path).expanduser().resolve()
    if not target.is_file():
        return {"ok": False, "error": f"Blend file not found: {target}"}
    try:
        subprocess.Popen(
            [blender_exe, str(target)],
            creationflags=DETACHED_PROCESS,
        )
        return {"ok": True, "blender": blender_exe, "opened": str(target)}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to launch Blender GUI: {exc}"}


def create_blender_3d_scene(
    prompt: str,
    project_name: str = "",
    bpy_script: str = "",
    open_gui: bool = True,
) -> dict[str, Any]:
    """Build 3D .blend scene."""
    blender_exe = find_blender_executable()
    if not blender_exe:
        return {
            "ok": False,
            "error": (
                "blender.exe was not found on this PC. Install Blender or set BLENDER_EXECUTABLE in .env."
            ),
        }

    projects_dir = get_blender_projects_dir()
    scripts_dir = projects_dir / "_scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)

    slug_src = project_name.strip() or prompt.strip() or "jarvis_scene"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", slug_src).strip("_")[:40] or "jarvis_scene"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    blend_path = projects_dir / f"{slug}_{stamp}.blend"
    script_path = scripts_dir / f"{slug}_{stamp}.py"

    blender_ver = _get_blender_version(blender_exe)
    safe_out = str(blend_path).replace("\\", "\\\\")

    if bpy_script.strip():
        code = _strip_code_fences(bpy_script)
        if "save_as_mainfile" not in code:
            code += f'\n\nbpy.ops.wm.save_as_mainfile(filepath=r"{safe_out}")\n'
    else:
        code = _generate_bpy_via_gemini(prompt, blend_path, blender_ver)

    last_err = ""
    for attempt in range(2):
        checkpoint()
        script_path.write_text(code, encoding="utf-8")
        try:
            proc = run_process(
                [blender_exe, "--background", "--python-exit-code", "1", "--python", str(script_path)],
                timeout=180 if current_context() and current_context().profile and current_context().profile.major else 60,
            )
            if proc.returncode == 0 and blend_path.is_file() and blend_path.stat().st_size > 0:
                opened = False
                if open_gui:
                    checkpoint()
                    gui_res = open_blend_file(str(blend_path))
                    opened = bool(gui_res.get("ok"))
                return {
                    "ok": True,
                    "blender": blender_exe,
                    "blender_version": blender_ver,
                    "blend_file": str(blend_path),
                    "script_file": str(script_path),
                    "opened_gui": opened,
                }
            last_err = (proc.stderr or proc.stdout or f"Exit code {proc.returncode}").strip()
        except (CommandCancelled, CommandTimeout):
            raise
        except Exception as exc:
            last_err = str(exc)

        if attempt == 0 and not bpy_script.strip():
            logger.warning("Blender bpy execution failed; attempting auto-repair (%s)", last_err[:200])
            code = _generate_bpy_via_gemini(prompt, blend_path, blender_ver, error_context=last_err)
        else:
            break

    return {
        "ok": False,
        "blender": blender_exe,
        "script_file": str(script_path),
        "error": f"Blender background build failed: {last_err[:800]}",
    }
