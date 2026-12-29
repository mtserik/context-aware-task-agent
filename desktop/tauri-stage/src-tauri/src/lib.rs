use serde::{Deserialize, Serialize};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::Mutex;
use tauri::{
    image::Image,
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, LogicalSize, Manager, PhysicalPosition, State, WebviewWindow,
};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

const COMPACT_W: f64 = 280.0;
const COMPACT_H: f64 = 355.0;
const EXPANDED_W: f64 = 690.0;
const EXPANDED_H: f64 = 465.0;
const STAGE_WS_PORT: u16 = 8765;

#[derive(Default)]
struct EngineState {
    python_child: Mutex<Option<Child>>,
    expanded: Mutex<bool>,
    repo_root: Mutex<Option<PathBuf>>,
}

#[derive(Serialize, Deserialize)]
struct SavedPos {
    x: i32,
    y: i32,
}

fn find_repo_root() -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("MAEVE_REPO_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("desktop").join("app.py").exists() {
            return Some(p);
        }
    }

    // Sobe a partir do executável (ex.: desktop/tauri-stage/src-tauri/target/release/maeve-desktop.exe)
    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent().map(Path::to_path_buf);
        while let Some(dir) = cur {
            if dir.join("desktop").join("app.py").exists() {
                return Some(dir);
            }
            cur = dir.parent().map(Path::to_path_buf);
        }
    }

    // Fallback pelo diretório de trabalho atual
    if let Ok(cwd) = std::env::current_dir() {
        let mut cur: Option<PathBuf> = Some(cwd);
        while let Some(dir) = cur {
            if dir.join("desktop").join("app.py").exists() {
                return Some(dir);
            }
            cur = dir.parent().map(Path::to_path_buf);
        }
    }
    None
}

fn pos_file_path(repo_root: &Path) -> PathBuf {
    repo_root.join("desktop").join(".stage_pos.json")
}

fn spawn_python_engine(repo_root: &Path) -> Option<Child> {
    let pythonw = repo_root
        .join("desktop")
        .join(".venv-desktop")
        .join("Scripts")
        .join("pythonw.exe");
    let python_exe = if pythonw.exists() {
        pythonw
    } else {
        repo_root
            .join("desktop")
            .join(".venv-desktop")
            .join("Scripts")
            .join("python.exe")
    };

    if !python_exe.exists() {
        eprintln!("Maeve Python venv não encontrado em: {:?}", python_exe);
        return None;
    }

    let mut cmd = Command::new(&python_exe);
    cmd.current_dir(repo_root).args([
        "-m",
        "desktop.app",
        "--stage",
        "headless",
        "--stage-port",
        &STAGE_WS_PORT.to_string(),
    ]);

    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    cmd.spawn().ok()
}

fn kill_python_engine(state: &EngineState) {
    if let Ok(mut guard) = state.python_child.lock() {
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

fn persist_window_pos(window: &WebviewWindow, state: &EngineState) {
    let repo_opt = state.repo_root.lock().ok().and_then(|g| g.clone());
    let Some(repo) = repo_opt else {
        return;
    };
    let Ok(pos) = window.outer_position() else {
        return;
    };
    let scale = window.scale_factor().unwrap_or(1.0);
    let is_expanded = state.expanded.lock().map(|g| *g).unwrap_or(false);

    let mut x = pos.x;
    let mut y = pos.y;
    if is_expanded {
        x += ((EXPANDED_W - COMPACT_W) * scale).round() as i32;
        y += ((EXPANDED_H - COMPACT_H) * scale).round() as i32;
    }
    let data = SavedPos { x, y };
    if let Ok(json_str) = serde_json::to_string(&data) {
        let _ = fs::write(pos_file_path(&repo), json_str);
    }
}

fn restore_initial_position(window: &WebviewWindow, repo_root: Option<&Path>) {
    let mut default_x = 100;
    let mut default_y = 100;
    let mut max_x = 1920;
    let mut max_y = 1080;

    if let Ok(Some(monitor)) = window.primary_monitor() {
        let m_size = monitor.size();
        let m_pos = monitor.position();
        let scale = monitor.scale_factor();
        let win_w = (COMPACT_W * scale).round() as i32;
        let win_h = (COMPACT_H * scale).round() as i32;
        max_x = m_pos.x + (m_size.width as i32) - win_w - (12.0 * scale).round() as i32;
        max_y = m_pos.y + (m_size.height as i32) - win_h - (64.0 * scale).round() as i32;
        default_x = (max_x - (12.0 * scale).round() as i32).max(12);
        default_y = max_y.max(12);
    }

    if let Some(repo) = repo_root {
        if let Ok(raw) = fs::read_to_string(pos_file_path(repo)) {
            if let Ok(saved) = serde_json::from_str::<SavedPos>(&raw) {
                let cx = saved.x.clamp(12, max_x.max(12));
                let cy = saved.y.clamp(12, max_y.max(12));
                let _ = window.set_position(PhysicalPosition::new(cx, cy));
                return;
            }
        }
    }

    let _ = window.set_position(PhysicalPosition::new(default_x, default_y));
}

#[tauri::command]
fn set_expanded(window: WebviewWindow, state: State<'_, EngineState>, expanded: bool) {
    let Ok(mut cur) = state.expanded.lock() else {
        return;
    };
    if *cur == expanded {
        return;
    }
    *cur = expanded;
    drop(cur);

    let scale = window.scale_factor().unwrap_or(1.0);
    let dx = ((EXPANDED_W - COMPACT_W) * scale).round() as i32;
    let dy = ((EXPANDED_H - COMPACT_H) * scale).round() as i32;

    if let Ok(pos) = window.outer_position() {
        if expanded {
            let new_x = (pos.x - dx).max(12);
            let new_y = (pos.y - dy).max(12);
            let _ = window.set_position(PhysicalPosition::new(new_x, new_y));
            let _ = window.set_size(LogicalSize::new(EXPANDED_W, EXPANDED_H));
        } else {
            let _ = window.set_size(LogicalSize::new(COMPACT_W, COMPACT_H));
            let _ = window.set_position(PhysicalPosition::new(pos.x + dx, pos.y + dy));
        }
    }
}

#[tauri::command]
fn save_position(window: WebviewWindow, state: State<'_, EngineState>) {
    persist_window_pos(&window, &state);
}

#[tauri::command]
fn frontend_log(state: State<'_, EngineState>, msg: String) {
    let repo_opt = state.repo_root.lock().ok().and_then(|g| g.clone());
    if let Some(repo) = repo_opt {
        let log_path = repo.join("desktop").join("tauri_frontend.log");
        let _ = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(log_path)
            .and_then(|mut f| {
                use std::io::Write;
                writeln!(f, "{}", msg)
            });
    }
}

#[tauri::command]
fn quit_app(app: AppHandle, state: State<'_, EngineState>) {
    if let Some(win) = app.get_webview_window("main") {
        persist_window_pos(&win, &state);
    }
    kill_python_engine(&state);
    app.exit(0);
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .manage(EngineState::default())
        .invoke_handler(tauri::generate_handler![set_expanded, save_position, quit_app, frontend_log])
        .setup(|app| {
            let repo = find_repo_root();
            let state = app.state::<EngineState>();
            if let Some(ref r) = repo {
                if let Ok(mut g) = state.repo_root.lock() {
                    *g = Some(r.clone());
                }
                if let Some(child) = spawn_python_engine(r) {
                    if let Ok(mut g) = state.python_child.lock() {
                        *g = Some(child);
                    }
                }
            }

            if let Some(win) = app.get_webview_window("main") {
                restore_initial_position(&win, repo.as_deref());
            }

            // System Tray nativo do Windows com ícone da Maeve
            let toggle_i = MenuItem::with_id(app, "toggle_vis", "Mostrar / Ocultar Maeve", true, None::<&str>)?;
            let mic_i = MenuItem::with_id(app, "orb_click", "Falar agora (Ctrl+Shift+M)", true, None::<&str>)?;
            let screen_i = MenuItem::with_id(app, "capture_screen", "Olhar minha tela", true, None::<&str>)?;
            let webcam_i = MenuItem::with_id(app, "capture_webcam", "Olhar webcam (1 frame)", true, None::<&str>)?;
            let stop_i = MenuItem::with_id(app, "interrupt", "Parar fala", true, None::<&str>)?;
            let sep = PredefinedMenuItem::separator(app)?;
            let quit_i = MenuItem::with_id(app, "quit", "Encerrar Maeve", true, None::<&str>)?;

            let menu = Menu::with_items(
                app,
                &[&toggle_i, &mic_i, &screen_i, &webcam_i, &stop_i, &sep, &quit_i],
            )?;

            let tray_icon = Image::from_bytes(include_bytes!("../icons/32x32.png"))
                .unwrap_or_else(|_| app.default_window_icon().unwrap().clone());

            let _tray = TrayIconBuilder::with_id("maeve-tray")
                .icon(tray_icon)
                .tooltip("Maeve Desktop — Assistente de Voz & Visão")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        let app = tray.app_handle();
                        if let Some(win) = app.get_webview_window("main") {
                            if win.is_visible().unwrap_or(true) {
                                let _ = win.hide();
                            } else {
                                let _ = win.show();
                                let _ = win.set_focus();
                            }
                        }
                    }
                })
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "toggle_vis" => {
                        if let Some(win) = app.get_webview_window("main") {
                            if win.is_visible().unwrap_or(true) {
                                let _ = win.hide();
                            } else {
                                let _ = win.show();
                                let _ = win.set_focus();
                            }
                        }
                    }
                    "orb_click" | "capture_screen" | "capture_webcam" | "interrupt" => {
                        let _ = app.emit("tray_action", event.id.as_ref());
                    }
                    "quit" => {
                        let st = app.state::<EngineState>();
                        if let Some(win) = app.get_webview_window("main") {
                            persist_window_pos(&win, &st);
                        }
                        kill_python_engine(&st);
                        app.exit(0);
                    }
                    _ => {}
                })
                .build(app)?;

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Erro ao inicializar Maeve Desktop (Tauri v2)");

    app.run(|app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            let st = app_handle.state::<EngineState>();
            kill_python_engine(&st);
        }
    });
}
