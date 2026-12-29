"""
Cria atalhos no Windows (Menu Iniciar, Área de Trabalho e Inicialização Automática)
para abrir o Maeve Desktop.

Prioridade automática:
1. Executável nativo Tauri v2 (`desktop/tauri-stage/src-tauri/target/release/maeve-desktop.exe`)
   com System Tray e ícone próprio da Maeve.
2. Fallback silencioso via `scripts/start_maeve_desktop.vbs` (pywebview) caso o `.exe` ainda não tenha sido compilado.

Uso:
  python scripts/install_windows_shortcut.py                  # Menu Iniciar + Área de Trabalho
  python scripts/install_windows_shortcut.py --autostart      # Também ativa ao ligar o Windows
  python scripts/install_windows_shortcut.py --remove-autostart
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys


REPO_DIR = Path(__file__).resolve().parent.parent
TAURI_EXE = REPO_DIR / "desktop" / "tauri-stage" / "src-tauri" / "target" / "release" / "maeve-desktop.exe"
MAEVE_ICO = REPO_DIR / "desktop" / "tauri-stage" / "src-tauri" / "icons" / "icon.ico"
VBS_LAUNCHER = REPO_DIR / "scripts" / "start_maeve_desktop.vbs"


def _create_lnk(
    lnk_path: Path,
    target: str,
    arguments: str,
    work_dir: Path,
    description: str,
    icon_loc: str,
) -> None:
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut('{str(lnk_path)}'); "
        f"$s.TargetPath = '{target}'; "
        f"$s.Arguments = '{arguments}'; "
        f"$s.WorkingDirectory = '{str(work_dir)}'; "
        f"$s.Description = '{description}'; "
        f"$s.IconLocation = '{icon_loc}'; "
        "$s.Save()"
    )
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=True,
    )


def main() -> None:
    if sys.platform != "win32":
        print("Este script é exclusivo para Windows.")
        sys.exit(1)

    parser = argparse.ArgumentParser(description="Instala atalhos do Maeve Desktop no Windows.")
    parser.add_argument("--no-desktop", action="store_true", help="Não criar atalho na Área de Trabalho.")
    parser.add_argument("--autostart", action="store_true", help="Iniciar Maeve Desktop automaticamente ao logar no Windows.")
    parser.add_argument("--remove-autostart", action="store_true", help="Remover da inicialização automática do Windows.")
    args = parser.parse_args()

    appdata = Path(os.environ["APPDATA"])
    start_menu_lnk = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Maeve Desktop.lnk"
    startup_lnk = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Maeve Desktop.lnk"
    desktop_lnk = Path.home() / "Desktop" / "Maeve Desktop.lnk"

    if args.remove_autostart:
        if startup_lnk.exists():
            startup_lnk.unlink()
            print(f"Removido da inicialização automática: {startup_lnk}")
        else:
            print("Maeve Desktop não estava na inicialização automática.")
        return

    icon_loc = str(MAEVE_ICO) if MAEVE_ICO.exists() else "shell32.dll,221"

    if TAURI_EXE.exists():
        target = str(TAURI_EXE)
        arguments = ""
        mode_label = "Tauri v2 nativo (maeve-desktop.exe)"
    elif VBS_LAUNCHER.exists():
        target = str(Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "wscript.exe")
        arguments = f'"{VBS_LAUNCHER}"'
        mode_label = "Launcher silencioso VBS (pywebview)"
    else:
        print("Erro: nenhum executável ou launcher do Maeve Desktop encontrado.")
        sys.exit(1)

    print(f"Modo selecionado: {mode_label}")
    _create_lnk(start_menu_lnk, target, arguments, REPO_DIR, "Maeve Desktop — Assistente de Voz & Visão", icon_loc)
    print(f"Atalho criado no Menu Iniciar: {start_menu_lnk}")

    if not args.no_desktop and desktop_lnk.parent.exists():
        _create_lnk(desktop_lnk, target, arguments, REPO_DIR, "Maeve Desktop — Assistente de Voz & Visão", icon_loc)
        print(f"Atalho criado na Área de Trabalho: {desktop_lnk}")

    if args.autostart:
        _create_lnk(startup_lnk, target, arguments, REPO_DIR, "Maeve Desktop (Auto-Start)", icon_loc)
        print(f"Auto-start ativado no Windows: {startup_lnk}")


if __name__ == "__main__":
    main()
