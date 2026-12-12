"""Unified Tool Registry & Dispatcher for J.A.R.V.I.S."""

from __future__ import annotations

from typing import Any, Callable

from tools.app_control import kill_process, launch_app, manage_window
from tools.blender_3d import create_blender_3d_scene, open_blend_file
from tools.browser_web import (
    fetch_and_summarize_webpage,
    open_url,
    play_youtube_video,
    search_google,
)
from tools.desktop_automation import (
    analyze_screen,
    detect_ui_coordinates,
    press_hotkey,
    take_screenshot,
    type_in_notepad,
    type_text,
)
from tools.image_caption import describe_image, describe_screen
from tools.email_comms import (
    list_email_accounts,
    check_email_connections,
    read_email,
    read_unread_emails,
    search_emails,
    send_email,
    send_whatsapp_message,
)
from tools.file_manager import (
    delete_file_or_folder,
    organize_folder,
    read_file_text,
    rename_or_move_file,
    search_files,
    write_file_text,
    zip_or_unzip,
)
from tools.memory_notes import (
    clipboard_control,
    forget_fact,
    list_notes,
    recall_facts,
    remember_fact,
    save_note,
)
from tools.system_hardware import (
    audio_control,
    brightness_control,
    connectivity_control,
    empty_recycle_bin,
    get_admin_and_hardware_status,
    manage_windows_service,
    power_control,
)
from tools.terminal_executor import run_terminal_command

ALL_TOOLS: list[Callable[..., Any]] = [
    launch_app,
    kill_process,
    manage_window,
    open_url,
    search_google,
    fetch_and_summarize_webpage,
    play_youtube_video,
    type_in_notepad,
    press_hotkey,
    type_text,
    take_screenshot,
    analyze_screen,
    describe_image,
    describe_screen,
    detect_ui_coordinates,
    create_blender_3d_scene,
    open_blend_file,
    read_file_text,
    write_file_text,
    rename_or_move_file,
    delete_file_or_folder,
    search_files,
    organize_folder,
    zip_or_unzip,
    audio_control,
    brightness_control,
    connectivity_control,
    empty_recycle_bin,
    get_admin_and_hardware_status,
    manage_windows_service,
    power_control,
    run_terminal_command,
    list_email_accounts,
    check_email_connections,
    read_email,
    read_unread_emails,
    search_emails,
    send_email,
    send_whatsapp_message,
    clipboard_control,
    remember_fact,
    recall_facts,
    forget_fact,
    save_note,
    list_notes,
]

TOOL_MAP: dict[str, Callable[..., Any]] = {fn.__name__: fn for fn in ALL_TOOLS}
