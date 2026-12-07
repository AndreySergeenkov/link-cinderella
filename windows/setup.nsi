Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID zlib

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "Sections.nsh"
!include "x64.nsh"

!define APP "Link Cinderella"
!define SUPPORT_URL "https://sergeenkov.com/support/"
!define SUPPORT_EMAIL "andrey@sergeenkov.com"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\LinkCinderella"

Var SupportQRBitmap
Var SupportHeadingFont

Name "${APP}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\${APP}"
InstallDirRegKey HKCU "${UNINSTALL_KEY}" "InstallLocation"

!define MUI_ABORTWARNING
!define MUI_ICON "link-cinderella.ico"
!define MUI_UNICON "link-cinderella.ico"
!define MUI_FINISHPAGE_TITLE "${APP} is installed"
!define MUI_FINISHPAGE_TEXT "Give your assistant the article URLs in this chat. The Guide under ${APP} in the Start menu includes terminal instructions."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
!insertmacro MUI_PAGE_COMPONENTS
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_PAGE_CUSTOMFUNCTION_SHOW ShowSupport
!define MUI_PAGE_CUSTOMFUNCTION_DESTROYED FreeSupportResources
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function ShowSupport
    ${If} ${RebootFlag}
        Return
    ${EndIf}
    ${NSD_GetText} $mui.FinishPage.Text $1
    ShowWindow $mui.FinishPage.Text ${SW_HIDE}

    ${NSD_CreateLabel} 120u 40u 195u 23u "♥  Support Link Cinderella"
    Pop $0
    ${NSD_AddStyle} $0 "${SS_CENTER}|${SS_CENTERIMAGE}"
    SetCtlColors $0 2D2308 FFD54A
    CreateFont $SupportHeadingFont "$(^Font)" 11 700
    SendMessage $0 ${WM_SETFONT} $SupportHeadingFont 1

    ${NSD_CreateButton} 120u 79u 104u 24u "&Donate to the project"
    Pop $0
    ${NSD_OnClick} $0 OpenSupportPage
    ${NSD_CreateLabel} 120u 109u 103u 29u "Or scan the QR code with your phone."
    Pop $0
    SetCtlColors $0 "${MUI_TEXTCOLOR}" "${MUI_BGCOLOR}"

    File "/oname=$PLUGINSDIR\support-qr.bmp" "support-qr.bmp"
    ${NSD_CreateBitmap} 234u 67u 80u 72u ""
    Pop $0
    ${NSD_SetStretchedImage} $0 "$PLUGINSDIR\support-qr.bmp" $SupportQRBitmap

    ${NSD_CreateLabel} 120u 148u 195u 39u "$1"
    Pop $0
    SetCtlColors $0 "${MUI_TEXTCOLOR}" "${MUI_BGCOLOR}"
FunctionEnd

Function OpenSupportPage
    Pop $0 ; nsDialogs passes the clicked button handle.
    ExecShell open "${SUPPORT_URL}"
FunctionEnd

Function FreeSupportResources
    ${If} $SupportQRBitmap != ""
        ${NSD_FreeImage} $SupportQRBitmap
    ${EndIf}
    ${If} $SupportHeadingFont != ""
        System::Call 'gdi32::DeleteObject(p $SupportHeadingFont)'
    ${EndIf}
FunctionEnd

Section "${APP}" SecCore
    SectionIn RO
    SetOutPath "$INSTDIR\runtime"
    File /r "${STAGE}\runtime\*"
    SetOutPath "$INSTDIR"
    File "Guide.txt"
    File "link-cinderella.cmd"
    File "link-cinderella.ico"
    File /oname=LICENSE.txt "..\LICENSE"
    FileOpen $0 "$INSTDIR\Installation.txt" w
    IfErrors +5
        FileWrite $0 "${APP} ${VERSION} installed.$\r$\n"
        FileWrite $0 "Support email: ${SUPPORT_EMAIL}$\r$\n"
        FileWrite $0 "Optional donation to support ${APP}: ${SUPPORT_URL}$\r$\n"
        FileClose $0
    WriteUninstaller "$INSTDIR\Uninstall.exe"
    CreateDirectory "$SMPROGRAMS\${APP}"
    CreateShortcut "$SMPROGRAMS\${APP}\Guide.lnk" "$INSTDIR\Guide.txt" "" "$INSTDIR\link-cinderella.ico"
    CreateShortcut "$SMPROGRAMS\${APP}\License.lnk" "$INSTDIR\LICENSE.txt"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${APP}"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\link-cinderella.ico"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
    WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
    WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
SectionEnd

!macro Connect CLIENT NAME
    nsExec::ExecToStack /TIMEOUT=30000 '"$INSTDIR\runtime\python.exe" -B -m link_cinderella.windows_launcher register ${CLIENT}'
    Pop $0
    Pop $1
    ${If} $0 != "0"
        DetailPrint "$1"
        SetErrorLevel 2
        MessageBox MB_OK|MB_ICONEXCLAMATION "Installation completed. Connecting to ${NAME} failed. Check that the assistant is installed, then run this installer again. See the installation log for details." /SD IDOK
    ${EndIf}
!macroend

Section /o "Connect to Codex" SecCodex
    !insertmacro Connect "codex" "Codex"
SectionEnd

Section /o "Connect to Claude Code" SecClaude
    !insertmacro Connect "claude" "Claude Code"
SectionEnd

Section /o "Create a desktop shortcut" SecDesktop
    CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\Guide.txt" "" "$INSTDIR\link-cinderella.ico"
SectionEnd

!insertmacro MUI_FUNCTION_DESCRIPTION_BEGIN
    !insertmacro MUI_DESCRIPTION_TEXT ${SecCore} "Local link auditing tool with Python included."
    !insertmacro MUI_DESCRIPTION_TEXT ${SecCodex} "Connects the tool to an existing Codex installation."
    !insertmacro MUI_DESCRIPTION_TEXT ${SecClaude} "Connects the tool to an existing Claude Code installation."
    !insertmacro MUI_DESCRIPTION_TEXT ${SecDesktop} "Adds a desktop shortcut that opens the Link Cinderella guide."
!insertmacro MUI_FUNCTION_DESCRIPTION_END

Function .onInit
    ${IfNot} ${IsNativeAMD64}
        MessageBox MB_OK|MB_ICONSTOP "This installer requires 64-bit Windows on an Intel or AMD processor." /SD IDOK
        SetErrorLevel 3
        Abort
    ${EndIf}
    ${GetParameters} $0
    ClearErrors
    ${GetOptions} $0 "/CODEX" $1
    ${IfNot} ${Errors}
        !insertmacro SelectSection ${SecCodex}
    ${EndIf}
    ClearErrors
    ${GetOptions} $0 "/CLAUDE" $1
    ${IfNot} ${Errors}
        !insertmacro SelectSection ${SecClaude}
    ${EndIf}
    ClearErrors
FunctionEnd

Function .onInstSuccess
    IfSilent 0 done
    ; A terminal or an agent can capture stdout even though this is a GUI installer.
    System::Call 'kernel32::GetStdHandle(i -11) p.r0'
    ${If} $0 P<> 0
    ${AndIf} $0 P<> -1
        GetErrorLevel $1
        ${If} $1 == 2
            FileWrite $0 "${APP} installed, but an assistant connection failed. Use link-cinderella.cmd in the installation folder to continue in this chat.$\r$\n"
        ${Else}
            FileWrite $0 "${APP} ${VERSION} installed. Send your article URLs in this chat. If its MCP tools are unavailable, use link-cinderella.cmd in the installation folder.$\r$\n"
        ${EndIf}
        FileWrite $0 "Support email: ${SUPPORT_EMAIL}$\r$\n"
        FileWrite $0 "Optional donation to support ${APP}: ${SUPPORT_URL}$\r$\n"
    ${EndIf}
    done:
FunctionEnd

Section "Uninstall"
    IfFileExists "$INSTDIR\runtime\python.exe" 0 remove_files
    nsExec::ExecToLog /TIMEOUT=30000 '"$INSTDIR\runtime\python.exe" -B -m link_cinderella.windows_launcher unregister codex'
    Pop $0
    nsExec::ExecToLog /TIMEOUT=30000 '"$INSTDIR\runtime\python.exe" -B -m link_cinderella.windows_launcher unregister claude'
    Pop $0
    remove_files:
    !include "${STAGE}\remove-runtime.nsh"
    Delete "$DESKTOP\${APP}.lnk"
    Delete "$SMPROGRAMS\${APP}\Guide.lnk"
    Delete "$SMPROGRAMS\${APP}\License.lnk"
    RMDir "$SMPROGRAMS\${APP}"
    Delete "$INSTDIR\Guide.txt"
    Delete "$INSTDIR\Installation.txt"
    Delete "$INSTDIR\link-cinderella.cmd"
    Delete "$INSTDIR\link-cinderella.ico"
    Delete "$INSTDIR\LICENSE.txt"
    Delete "$INSTDIR\Uninstall.exe"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "${UNINSTALL_KEY}"
SectionEnd
