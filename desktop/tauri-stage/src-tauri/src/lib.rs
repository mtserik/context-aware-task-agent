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
const COMPACT_H: f64 = 368.0;
const EXPANDED_W: f64 = 780.0;
const EXPANDED_H: f64 = 520.0;
const LARGE_W: f64 = 980.0;
const LARGE_H: f64 = 660.0;
const MIN_SCALE: f64 = 0.75;
const MAX_SCALE: f64 = 1.40;
const STAGE_WS_PORT: u16 = 8765;

#[derive(Clone, Copy, PartialEq, Eq)]
enum WindowMode {
    Compact,
    Expanded,
    Large,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum CardSidePref {
    Auto,
    Left,
    Right,
}

impl CardSidePref {
    fn from_str(s: &str) -> Self {
        match s.trim().to_lowercase().as_str() {
            "left" => Self::Left,
            "right" => Self::Right,
            _ => Self::Auto,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Left => "left",
            Self::Right => "right",
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ResolvedSide {
    Left,
    Right,
}

impl ResolvedSide {
    fn as_str(self) -> &'static str {
        match self {
            Self::Left => "left",
            Self::Right => "right",
        }
    }
}

struct LayoutState {
    mode: WindowMode,
    ui_scale: f64,
    card_side_pref: CardSidePref,
    resolved_side: ResolvedSide,
}

impl Default for LayoutState {
    fn default() -> Self {
        Self {
            mode: WindowMode::Compact,
            ui_scale: 1.0,
            card_side_pref: CardSidePref::Auto,
            resolved_side: ResolvedSide::Left,
        }
    }
}

#[derive(Default)]
struct EngineState {
    python_child: Mutex<Option<Child>>,
    layout: Mutex<LayoutState>,
    repo_root: Mutex<Option<PathBuf>>,
}

#[derive(Serialize, Deserialize)]
struct SavedState {
    x: i32,
    y: i32,
    #[serde(default = "default_scale")]
    scale: f64,
    #[serde(default = "default_card_side")]
    card_side: String,
}

#[derive(Serialize)]
struct LayoutInfo {
    scale: f64,
    card_side_pref: String,
    resolved_side: String,
}

fn default_scale() -> f64 {
    1.0
}

fn default_card_side() -> String {
    "auto".to_string()
}

fn clamp_scale(scale: f64) -> f64 {
    if !scale.is_finite() {
        return 1.0;
    }
    scale.clamp(MIN_SCALE, MAX_SCALE)
}

fn dims_for(mode: WindowMode, ui_scale: f64) -> (f64, f64) {
    let s = clamp_scale(ui_scale);
    match mode {
        WindowMode::Compact => ((COMPACT_W * s).round(), (COMPACT_H * s).round()),
        WindowMode::Expanded => ((EXPANDED_W * s).round(), (EXPANDED_H * s).round()),
        WindowMode::Large => ((LARGE_W * s).round(), (LARGE_H * s).round()),
    }
}

fn compute_resolved_side(
    window: &WebviewWindow,
    pref: CardSidePref,
    mode: WindowMode,
    ui_scale: f64,
    current_side: ResolvedSide,
) -> ResolvedSide {
    match pref {
        CardSidePref::Left => ResolvedSide::Left,
        CardSidePref::Right => ResolvedSide::Right,
        CardSidePref::Auto => {
            let Ok(pos) = window.outer_position() else {
                return current_side;
            };
            let dpi = window.scale_factor().unwrap_or(1.0);
            let (cur_w, _) = dims_for(mode, ui_scale);
            let (cmp_w, _) = dims_for(WindowMode::Compact, ui_scale);
            let avatar_left = match current_side {
                ResolvedSide::Left => pos.x + ((cur_w - cmp_w) * dpi).round() as i32,
                ResolvedSide::Right => pos.x,
            };
            let avatar_center_x = avatar_left + ((cmp_w * dpi) / 2.0).round() as i32;

            if let Ok(Some(monitor)) = window.current_monitor().or_else(|_| window.primary_monitor()) {
                let m_pos = monitor.position();
                let m_size = monitor.size();
                let monitor_center_x = m_pos.x + (m_size.width as i32) / 2;
                if avatar_center_x < monitor_center_x {
                    return ResolvedSide::Right;
                }
            }
            ResolvedSide::Left
        }
    }
}

fn find_repo_root() -> Option<PathBuf> {
    if let Ok(env_dir) = std::env::var("MAEVE_REPO_DIR") {
        let p = PathBuf::from(env_dir);
        if p.join("desktop").join("app.py").exists() {
            return Some(p);
        }
    }

    if let Ok(exe) = std::env::current_exe() {
        let mut cur = exe.parent().map(Path::to_path_buf);
        while let Some(dir) = cur {
            if dir.join("desktop").join("app.py").exists() {
                return Some(dir);
            }
            cur = dir.parent().map(Path::to_path_buf);
        }
    }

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

fn persist_window_state(window: &WebviewWindow, state: &EngineState) {
    let repo_opt = state.repo_root.lock().ok().and_then(|g| g.clone());
    let Some(repo) = repo_opt else {
        return;
    };
    let Ok(pos) = window.outer_position() else {
        return;
    };
    let dpi = window.scale_factor().unwrap_or(1.0);
    let (mode, ui_scale, pref, side) = state
        .layout
        .lock()
        .map(|g| (g.mode, g.ui_scale, g.card_side_pref, g.resolved_side))
        .unwrap_or((WindowMode::Compact, 1.0, CardSidePref::Auto, ResolvedSide::Left));

    let (cur_w, cur_h) = dims_for(mode, ui_scale);
    let (cmp_w, cmp_h) = dims_for(WindowMode::Compact, ui_scale);

    // Salva sempre a âncora equivalente ao canto superior-esquerdo do avatar compacto
    let x = match side {
        ResolvedSide::Left => pos.x + ((cur_w - cmp_w) * dpi).round() as i32,
        ResolvedSide::Right => pos.x,
    };
    let y = pos.y + ((cur_h - cmp_h) * dpi).round() as i32;

    let data = SavedState {
        x,
        y,
        scale: ui_scale,
        card_side: pref.as_str().to_string(),
    };
    if let Ok(json_str) = serde_json::to_string(&data) {
        let _ = fs::write(pos_file_path(&repo), json_str);
    }
}

fn restore_initial_layout(window: &WebviewWindow, state: &EngineState, repo_root: Option<&Path>) {
    let mut loaded_scale = 1.0;
    let mut loaded_pref = CardSidePref::Auto;
    let mut saved_pos: Option<(i32, i32)> = None;

    if let Some(repo) = repo_root {
        if let Ok(raw) = fs::read_to_string(pos_file_path(repo)) {
            if let Ok(saved) = serde_json::from_str::<SavedState>(&raw) {
                loaded_scale = clamp_scale(saved.scale);
                loaded_pref = CardSidePref::from_str(&saved.card_side);
                saved_pos = Some((saved.x, saved.y));
            }
        }
    }

    let (cmp_w, cmp_h) = dims_for(WindowMode::Compact, loaded_scale);
    let _ = window.set_size(LogicalSize::new(cmp_w, cmp_h));

    let mut default_x = 100;
    let mut default_y = 100;
    let mut min_x = 12;
    let mut min_y = 12;
    let mut max_x = 1920;
    let mut max_y = 1080;

    if let Ok(Some(monitor)) = window.primary_monitor() {
        let m_size = monitor.size();
        let m_pos = monitor.position();
        let dpi = monitor.scale_factor();
        let win_w = (cmp_w * dpi).round() as i32;
        let win_h = (cmp_h * dpi).round() as i32;
        min_x = m_pos.x + 8;
        min_y = m_pos.y + 8;
        max_x = m_pos.x + (m_size.width as i32) - win_w - (12.0 * dpi).round() as i32;
        max_y = m_pos.y + (m_size.height as i32) - win_h - (56.0 * dpi).round() as i32;
        default_x = (max_x - (12.0 * dpi).round() as i32).max(min_x);
        default_y = max_y.max(min_y);
    }

    if let Some((sx, sy)) = saved_pos {
        let cx = sx.clamp(min_x, max_x.max(min_x));
        let cy = sy.clamp(min_y, max_y.max(min_y));
        let _ = window.set_position(PhysicalPosition::new(cx, cy));
    } else {
        let _ = window.set_position(PhysicalPosition::new(default_x, default_y));
    }

    let resolved = compute_resolved_side(
        window,
        loaded_pref,
        WindowMode::Compact,
        loaded_scale,
        ResolvedSide::Left,
    );

    if let Ok(mut guard) = state.layout.lock() {
        guard.mode = WindowMode::Compact;
        guard.ui_scale = loaded_scale;
        guard.card_side_pref = loaded_pref;
        guard.resolved_side = resolved;
    }
}

fn apply_window_geometry(
    window: &WebviewWindow,
    old_mode: WindowMode,
    old_scale: f64,
    old_side: ResolvedSide,
    new_mode: WindowMode,
    new_scale: f64,
    new_side: ResolvedSide,
) {
    let dpi = window.scale_factor().unwrap_or(1.0);
    let (old_w, old_h) = dims_for(old_mode, old_scale);
    let (old_cmp_w, _) = dims_for(WindowMode::Compact, old_scale);
    let (new_w, new_h) = dims_for(new_mode, new_scale);
    let (new_cmp_w, _) = dims_for(WindowMode::Compact, new_scale);

    if let Ok(pos) = window.outer_position() {
        // Calcula a posição física do avatar antes da transição e mantém o avatar ancorado no lugar
        let old_avatar_left = match old_side {
            ResolvedSide::Left => pos.x + ((old_w - old_cmp_w) * dpi).round() as i32,
            ResolvedSide::Right => pos.x,
        };
        let old_avatar_right = old_avatar_left + (old_cmp_w * dpi).round() as i32;
        let bottom_anchor = pos.y + (old_h * dpi).round() as i32;

        let mut new_x = match new_side {
            // Avatar ancorado à direita; cards crescem para a esquerda
            ResolvedSide::Left => old_avatar_right - (new_w * dpi).round() as i32,
            // Avatar ancorado à esquerda; cards crescem para a direita
            ResolvedSide::Right => old_avatar_left,
        };
        let mut new_y = bottom_anchor - (new_h * dpi).round() as i32;

        // Se mudou apenas a escala com avatar ancorado à esquerda, mantém o left do avatar
        let _ = new_cmp_w;

        if let Ok(Some(monitor)) = window.current_monitor().or_else(|_| window.primary_monitor()) {
            let m_pos = monitor.position();
            let m_size = monitor.size();
            let min_x = m_pos.x + 8;
            let min_y = m_pos.y + 8;
            let max_x = m_pos.x + (m_size.width as i32) - (new_w * dpi).round() as i32 - 8;
            let max_y = m_pos.y + (m_size.height as i32) - (new_h * dpi).round() as i32 - 8;
            new_x = new_x.clamp(min_x, max_x.max(min_x));
            new_y = new_y.clamp(min_y, max_y.max(min_y));
        } else {
            new_x = new_x.max(8);
            new_y = new_y.max(8);
        }

        let growing = new_w >= old_w && new_h >= old_h;
        if growing {
            let _ = window.set_position(PhysicalPosition::new(new_x, new_y));
            let _ = window.set_size(LogicalSize::new(new_w, new_h));
        } else {
            let _ = window.set_size(LogicalSize::new(new_w, new_h));
            let _ = window.set_position(PhysicalPosition::new(new_x, new_y));
        }
    } else {
        let _ = window.set_size(LogicalSize::new(new_w, new_h));
    }
}

#[tauri::command]
fn set_window_mode(window: WebviewWindow, state: State<'_, EngineState>, mode: String) -> String {
    let target = match mode.trim().to_lowercase().as_str() {
        "large" => WindowMode::Large,
        "expanded" => WindowMode::Expanded,
        _ => WindowMode::Compact,
    };

    let (old_mode, ui_scale, pref, old_side) = {
        let Ok(guard) = state.layout.lock() else {
            return "left".to_string();
        };
        (guard.mode, guard.ui_scale, guard.card_side_pref, guard.resolved_side)
    };

    let new_side = compute_resolved_side(&window, pref, old_mode, ui_scale, old_side);
    if old_mode == target && old_side == new_side {
        return new_side.as_str().to_string();
    }

    if let Ok(mut guard) = state.layout.lock() {
        guard.mode = target;
        guard.resolved_side = new_side;
    }

    apply_window_geometry(&window, old_mode, ui_scale, old_side, target, ui_scale, new_side);
    new_side.as_str().to_string()
}

#[tauri::command]
fn set_expanded(window: WebviewWindow, state: State<'_, EngineState>, expanded: bool) -> String {
    let mode_str = if expanded { "expanded" } else { "compact" }.to_string();
    set_window_mode(window, state, mode_str)
}

#[tauri::command]
fn set_card_side(window: WebviewWindow, state: State<'_, EngineState>, side: String) -> LayoutInfo {
    let new_pref = CardSidePref::from_str(&side);
    let (cur_mode, ui_scale, old_side) = {
        let Ok(guard) = state.layout.lock() else {
            return LayoutInfo {
                scale: 1.0,
                card_side_pref: new_pref.as_str().to_string(),
                resolved_side: "left".to_string(),
            };
        };
        (guard.mode, guard.ui_scale, guard.resolved_side)
    };

    let new_resolved = compute_resolved_side(&window, new_pref, cur_mode, ui_scale, old_side);
    if let Ok(mut guard) = state.layout.lock() {
        guard.card_side_pref = new_pref;
        guard.resolved_side = new_resolved;
    }

    if old_side != new_resolved {
        apply_window_geometry(&window, cur_mode, ui_scale, old_side, cur_mode, ui_scale, new_resolved);
    }
    persist_window_state(&window, &state);

    LayoutInfo {
        scale: ui_scale,
        card_side_pref: new_pref.as_str().to_string(),
        resolved_side: new_resolved.as_str().to_string(),
    }
}

#[tauri::command]
fn set_ui_scale(window: WebviewWindow, state: State<'_, EngineState>, scale: f64) -> f64 {
    let clamped = clamp_scale(scale);
    let (cur_mode, old_scale, cur_side) = {
        let Ok(mut guard) = state.layout.lock() else {
            return clamped;
        };
        let prev_scale = guard.ui_scale;
        if (prev_scale - clamped).abs() < 0.005 {
            return clamped;
        }
        guard.ui_scale = clamped;
        (guard.mode, prev_scale, guard.resolved_side)
    };

    apply_window_geometry(&window, cur_mode, old_scale, cur_side, cur_mode, clamped, cur_side);
    persist_window_state(&window, &state);
    clamped
}

#[tauri::command]
fn get_layout_state(window: WebviewWindow, state: State<'_, EngineState>) -> LayoutInfo {
    let (mode, ui_scale, pref, cur_side) = state
        .layout
        .lock()
        .map(|g| (g.mode, g.ui_scale, g.card_side_pref, g.resolved_side))
        .unwrap_or((WindowMode::Compact, 1.0, CardSidePref::Auto, ResolvedSide::Left));
    let resolved = compute_resolved_side(&window, pref, mode, ui_scale, cur_side);
    if let Ok(mut guard) = state.layout.lock() {
        guard.resolved_side = resolved;
    }
    LayoutInfo {
        scale: ui_scale,
        card_side_pref: pref.as_str().to_string(),
        resolved_side: resolved.as_str().to_string(),
    }
}

#[tauri::command]
fn get_ui_scale(state: State<'_, EngineState>) -> f64 {
    state.layout.lock().map(|g| g.ui_scale).unwrap_or(1.0)
}

#[tauri::command]
fn show_stage_window(window: WebviewWindow) {
    let _ = window.unminimize();
    if !window.is_visible().unwrap_or(true) {
        let _ = window.show();
    }
    let _ = window.set_always_on_top(true);
}

#[tauri::command]
fn hide_stage_window(window: WebviewWindow, state: State<'_, EngineState>) {
    persist_window_state(&window, &state);
    let _ = window.hide();
}

#[tauri::command]
fn save_position(window: WebviewWindow, state: State<'_, EngineState>) -> LayoutInfo {
    let (mode, ui_scale, pref, old_side) = state
        .layout
        .lock()
        .map(|g| (g.mode, g.ui_scale, g.card_side_pref, g.resolved_side))
        .unwrap_or((WindowMode::Compact, 1.0, CardSidePref::Auto, ResolvedSide::Left));

    let new_side = compute_resolved_side(&window, pref, mode, ui_scale, old_side);
    if let Ok(mut guard) = state.layout.lock() {
        guard.resolved_side = new_side;
    }
    if old_side != new_side && mode != WindowMode::Compact {
        apply_window_geometry(&window, mode, ui_scale, old_side, mode, ui_scale, new_side);
    }
    persist_window_state(&window, &state);

    LayoutInfo {
        scale: ui_scale,
        card_side_pref: pref.as_str().to_string(),
        resolved_side: new_side.as_str().to_string(),
    }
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
        persist_window_state(&win, &state);
    }
    kill_python_engine(&state);
    app.exit(0);
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .manage(EngineState::default())
        .invoke_handler(tauri::generate_handler![
            set_expanded,
            set_window_mode,
            set_card_side,
            set_ui_scale,
            get_ui_scale,
            get_layout_state,
            show_stage_window,
            hide_stage_window,
            save_position,
            quit_app,
            frontend_log
        ])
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
                restore_initial_layout(&win, &state, repo.as_deref());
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
                                let st = app.state::<EngineState>();
                                persist_window_state(&win, &st);
                                let _ = win.hide();
                            } else {
                                let _ = win.unminimize();
                                let _ = win.show();
                                let _ = win.set_always_on_top(true);
                                let _ = win.set_focus();
                            }
                        }
                    }
                })
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "toggle_vis" => {
                        if let Some(win) = app.get_webview_window("main") {
                            if win.is_visible().unwrap_or(true) {
                                let st = app.state::<EngineState>();
                                persist_window_state(&win, &st);
                                let _ = win.hide();
                            } else {
                                let _ = win.unminimize();
                                let _ = win.show();
                                let _ = win.set_always_on_top(true);
                                let _ = win.set_focus();
                            }
                        }
                    }
                    "orb_click" | "capture_screen" | "capture_webcam" | "interrupt" => {
                        if let Some(win) = app.get_webview_window("main") {
                            let _ = win.unminimize();
                            let _ = win.show();
                            let _ = win.set_always_on_top(true);
                        }
                        let _ = app.emit("tray_action", event.id.as_ref());
                    }
                    "quit" => {
                        let st = app.state::<EngineState>();
                        if let Some(win) = app.get_webview_window("main") {
                            persist_window_state(&win, &st);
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
