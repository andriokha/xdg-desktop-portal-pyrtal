# xdg-desktop-portal-pyrtal

A minimal desktop portal for any Wayland compositor.

Can be used standalone to implement all supported portals or selectively pick them.

## Portals

- Global Shortcuts
  - requires the user to setup exec triggers
- Remote Desktop
  - requires [zwp_virtual_keyboard_v1](https://wayland.app/protocols/virtual-keyboard-unstable-v1)
  - requires `xdg-desktop-portal-gtk` for the permission dialog
  - only supports keysym replay
  - should work with wide range of Latin characters (defaults to `--layout=eu`)
- Access
  - permission prompts of other portals, such as Camera, Location, Screenshot and Wallpaper
  - passed on to `xdg-desktop-portal-gtk`, so that Remote Desktop can stop typing while one is open

Known to work on:
  - wlroots (labwc, Sway etc.)
  - COSMIC
  - Hyprland

## Requirements

- Python 3
- `dbus-fast`
- `pywayland` (optional, required for Remote Desktop) 
- `xkbcommon` (optional, required for Remote Desktop)
- `xdg-desktop-portal-gtk` (required for Remote Desktop and for permission prompts)

## Install

Install the required dependencies on Debian/Ubuntu and derivatives:

```bash
sudo apt install python3-dbus-fast python3-pywayland python3-xkbcommon xdg-desktop-portal-gtk
```

Install the required dependencies on Fedora and derivatives:

```bash
sudo dnf install python3-dbus-fast python3-pywayland python3-xkbcommon xdg-desktop-portal-gtk
```

Install the required dependencies on Arch Linux and derivatives:

```bash
sudo pacman -S python-dbus-fast python-pywayland python-xkbcommon xdg-desktop-portal-gtk
```

To install pyrtal for the current desktop, the following commands as your own user will create all necessary service files and overrides on systemd enabled systems:

```sh
git clone https://github.com/hifi/xdg-desktop-portal-pyrtal
cd xdg-desktop-portal-pyrtal
python3 -m pyrtal install
```

You should be able to run `pyrtal` directly given `~/.local/bin` is in your _$PATH_ and it should immediately be activated for the current session.
For global shortcuts to register you need to either logout and login again or restart the relevant programs.

If you installed pyrtal before it handled the permission prompts of other portals, run `pyrtal install` again.

### Falling back to a virtual environment

If your distribution's package manager doesn't provide `dbus-fast`, `pywayland`, or `xkbcommon`, you can always use a Python virtual environment. Example for Debian based distributions:

```bash
sudo apt install python3-venv python3-pip libxkbcommon-dev xdg-desktop-portal-gtk
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python3 -m pyrtal install
```

## Usage

Remote Desktop asks for permission each time an application starts a session to type into other windows. If the dialog can't be shown, access is denied.

Only one permission dialog is shown at a time, and an application can only have one Remote Desktop request waiting. If you deny a request, or the application cancels it while the dialog is open, further requests from that application are denied without asking for 30 seconds. An application outside a sandbox can get around the limits per application, but not show several dialogs at once.

The application name in the dialog is only verified for sandboxed applications, such as Flatpaks. Any other application can tell `xdg-desktop-portal` that it is, for example, `org.keepassxc.KeePassXC`, and pyrtal can't detect that. Deny the request if you didn't just do something that needs it, such as using AutoType.

While a permission dialog is open, pyrtal ignores key presses from all applications, so that an application you already allowed can't approve the dialog itself. If a dialog interrupts AutoType, the rest of the text isn't typed.

This only covers pyrtal's own dialog and the permission prompts listed under Access above. An allowed application can still type into anything else that has focus, including file choosers, screen sharing pickers and terminals, so only allow applications you trust.

### List registered shortcuts
```sh
pyrtal list
```

### Trigger a shortcut
```sh
pyrtal trigger org.keepassxc.KeePassXC autotype
```

## Uninstall

To completely uninstall pyrtal from the current user, execute the following command and it will do its best to cleanup everything:

```sh
pyrtal uninstall
```

## Note on LLMs
Development of this utility has been heavily sped up with LLMs. The code isn't slop, though, but if you have a thing against AI written code then this may not be for you.
