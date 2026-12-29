' Inicia o Maeve Desktop silenciosamente no Windows (sem janela de terminal).
' Logs gravados automaticamente em desktop\maeve_desktop.log.
Option Explicit

Dim fso, shell, scriptDir, repoDir, pythonw, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
repoDir = fso.GetParentFolderName(scriptDir)
pythonw = fso.BuildPath(repoDir, "desktop\.venv-desktop\Scripts\pythonw.exe")

If Not fso.FileExists(pythonw) Then
    MsgBox "Ambiente desktop\.venv-desktop não encontrado em:" & vbCrLf & pythonw, vbCritical, "Maeve Desktop"
    WScript.Quit 1
End If

shell.CurrentDirectory = repoDir
cmd = """" & pythonw & """ -m desktop.app"
shell.Run cmd, 0, False
