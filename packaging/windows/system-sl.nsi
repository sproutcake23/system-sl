; NSIS Installer Script for system-sl
; Build with: makensis system-sl.nsi
; Requires NSIS 3.x

!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"

;--------------------------------
; General Settings
;--------------------------------
Name "Arise"
OutFile "system-sl-setup.exe"
InstallDir "$LOCALAPPDATA\system-sl"
InstallDirRegKey HKCU "Software\system-sl" ""
RequestExecutionLevel user
Unicode true

;--------------------------------
; Version
;--------------------------------
VIProductVersion "1.2.0.0"
VIAddVersionKey "ProductName" "Arise"
VIAddVersionKey "CompanyName" "sproutcake23"
VIAddVersionKey "LegalCopyright" "GPL-3.0-or-later"
VIAddVersionKey "FileDescription" "Solo Leveling-inspired task management system"
VIAddVersionKey "FileVersion" "1.2.0"

;--------------------------------
; MUI Settings
;--------------------------------
!define MUI_ABORTWARNING
!define MUI_ICON "system-sl.ico"
!define MUI_UNICON "system-sl.ico"

!define MUI_WELCOMEPAGE_TITLE "Welcome to Arise Setup"
!define MUI_WELCOMEPAGE_TEXT "This wizard will install Arise - a Solo Leveling-inspired task management system on your computer."
!define MUI_FINISHPAGE_TITLE "Setup Complete"
!define MUI_FINISHPAGE_TEXT "Arise has been installed. Click Finish to launch the application."

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "LICENSE"
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_WELCOME
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH

!insertmacro MUI_LANGUAGE "English"

;--------------------------------
; Sections
;--------------------------------
Section "Main Program" SecMain
    SetOutPath "$INSTDIR"

    ; Main executable
    File "system-sl.exe"

    ; Assets (sounds)
    SetOutPath "$INSTDIR\sounds"
    File /r "sounds\*.mp3"

    ; Legal notices
    SetOutPath "$INSTDIR\licenses"
    File "LICENSE"
    File "NOTICE"
    File "TRADEMARK.md"
    File "THIRD_PARTY_NOTICES.md"
    File "sounds\CREDITS.md"

    ; Create uninstaller
    WriteUninstaller "$INSTDIR\uninstall.exe"

    ; Registry for uninstaller
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl" \
        "DisplayName" "Arise"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl" \
        "UninstallString" "$INSTDIR\uninstall.exe"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl" \
        "DisplayVersion" "1.2.0"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl" \
        "Publisher" "sproutcake23"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl" \
        "URLInfoAbout" "https://github.com/sproutcake23/System-SL"

    ; Store install path for updates
    WriteRegStr HKCU "Software\system-sl" "" "$INSTDIR"
SectionEnd

Section "Start Menu Shortcuts" SecStartMenu
    CreateDirectory "$SMPROGRAMS\Arise"
    CreateShortcut "$SMPROGRAMS\Arise\Arise.lnk" "$INSTDIR\system-sl.exe" "" "$INSTDIR\system-sl.exe" 0
    CreateShortcut "$SMPROGRAMS\Arise\Uninstall.lnk" "$INSTDIR\uninstall.exe"
SectionEnd

Section "Desktop Shortcut" SecDesktop
    CreateShortcut "$DESKTOP\Arise.lnk" "$INSTDIR\system-sl.exe" "" "$INSTDIR\system-sl.exe" 0
SectionEnd

;--------------------------------
; Uninstaller
;--------------------------------
Section "Uninstall"
    ; Remove files
    Delete "$INSTDIR\system-sl.exe"
    Delete "$INSTDIR\system-sl.exe.old"
    Delete "$INSTDIR\system-sl.exe.new"
    Delete "$INSTDIR\uninstall.exe"

    ; Remove sounds directory
    RMDir /r "$INSTDIR\sounds"

    ; Remove legal notices
    Delete "$INSTDIR\licenses\LICENSE"
    Delete "$INSTDIR\licenses\NOTICE"
    Delete "$INSTDIR\licenses\TRADEMARK.md"
    Delete "$INSTDIR\licenses\THIRD_PARTY_NOTICES.md"
    Delete "$INSTDIR\licenses\CREDITS.md"
    RMDir "$INSTDIR\licenses"

    ; Remove managed ActivityWatch downloads (binaries and local database)
    RMDir /r "$LOCALAPPDATA\system-sl\activitywatch"

    ; Remove main directory
    RMDir "$INSTDIR"

    ; Remove shortcuts, including pre-rebrand shortcuts left by upgrades
    Delete "$SMPROGRAMS\Arise\Arise.lnk"
    Delete "$SMPROGRAMS\Arise\Uninstall.lnk"
    RMDir "$SMPROGRAMS\Arise"
    Delete "$DESKTOP\Arise.lnk"
    Delete "$SMPROGRAMS\THE SYSTEM\THE SYSTEM.lnk"
    Delete "$SMPROGRAMS\THE SYSTEM\Uninstall.lnk"
    RMDir "$SMPROGRAMS\THE SYSTEM"
    Delete "$DESKTOP\THE SYSTEM.lnk"

    ; Remove the autostart entries, or Windows keeps launching a deleted exe
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "SL-Notifier"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "SL-ActivityWatch"

    ; Remove ActivityWatch settings, lock/PID files and rotating supervisor log
    Delete "$APPDATA\system-sl\aw_settings.json"
    Delete "$APPDATA\system-sl\aw_settings.json.lock"
    Delete "$APPDATA\system-sl\aw_daemon.pid"
    Delete "$APPDATA\system-sl\aw_daemon.lock"
    Delete "$APPDATA\system-sl\system-sl-aw.log*"
    ; Only removes the directory when no other application files remain.
    RMDir "$APPDATA\system-sl"

    ; Remove registry
    DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\system-sl"
    DeleteRegKey HKCU "Software\system-sl"
SectionEnd

;--------------------------------
; Functions
;--------------------------------
Function .onInit
    ; Check if already installed
    ReadRegStr $0 HKCU "Software\system-sl" ""
    ${If} $0 != ""
        MessageBox MB_YESNO|MB_ICONQUESTION \
            "Arise is already installed. Do you want to reinstall?" \
            IDYES +2
        Abort
    ${EndIf}
FunctionEnd

Function un.onUninstallSuccess
    HideWindow
    MessageBox MB_OK|MB_ICONINFORMATION "Arise has been successfully uninstalled."
FunctionEnd