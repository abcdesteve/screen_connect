use std::sync::{Arc, RwLock};

use ironrdp_server::{KeyboardEvent, MouseButton, MouseEvent, RdpServerInputHandler};
use tracing::trace;
use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
    INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT, KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE, KEYEVENTF_UNICODE, MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_HWHEEL, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, MOUSEEVENTF_MIDDLEDOWN,
    MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_MOVE, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_WHEEL, MOUSEEVENTF_XDOWN, MOUSEEVENTF_XUP, MOUSEINPUT,
    SendInput,
};
use windows_sys::Win32::UI::WindowsAndMessaging::{
    GetSystemMetrics, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
    XBUTTON1, XBUTTON2,
};

use crate::capture::CaptureRect;

const VK_PAUSE: u16 = 0x13;

pub struct Win32InputHandler {
    rect: Arc<RwLock<CaptureRect>>,
}

impl Win32InputHandler {
    pub fn new(rect: Arc<RwLock<CaptureRect>>) -> Self {
        Self { rect }
    }

    fn current_rect(&self) -> CaptureRect {
        *self.rect.read().expect("capture rect lock poisoned")
    }

    fn map_to_virtual_desktop(&self, x: u16, y: u16) -> (i32, i32) {
        let rect = self.current_rect();
        let out_w = i64::from(rect.width).max(1);
        let out_h = i64::from(rect.height).max(1);
        let src_w = i64::from(rect.src_width).max(1);
        let src_h = i64::from(rect.src_height).max(1);

        let clamped_x = i64::from(x).min(out_w.saturating_sub(1));
        let clamped_y = i64::from(y).min(out_h.saturating_sub(1));

        // Scale RDP output coordinates back to physical monitor coordinates when --scale < 1.0
        let scaled_x = ((clamped_x * src_w) / out_w) as i32;
        let scaled_y = ((clamped_y * src_h) / out_h) as i32;

        let gx = rect.x + scaled_x;
        let gy = rect.y + scaled_y;

        let vx = unsafe { GetSystemMetrics(SM_XVIRTUALSCREEN) };
        let vy = unsafe { GetSystemMetrics(SM_YVIRTUALSCREEN) };
        let vw = unsafe { GetSystemMetrics(SM_CXVIRTUALSCREEN) }.max(1);
        let vh = unsafe { GetSystemMetrics(SM_CYVIRTUALSCREEN) }.max(1);

        let denom_x = i64::from((vw - 1).max(1));
        let denom_y = i64::from((vh - 1).max(1));

        let dx = ((i64::from(gx - vx) * 65535 + denom_x / 2) / denom_x).clamp(0, 65535) as i32;
        let dy = ((i64::from(gy - vy) * 65535 + denom_y / 2) / denom_y).clamp(0, 65535) as i32;
        (dx, dy)
    }

    fn send_mouse_input(dx: i32, dy: i32, mouse_data: u32, flags: u32) {
        let input = INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: mouse_data,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        unsafe {
            SendInput(1, &input, std::mem::size_of::<INPUT>() as i32);
        }
    }

    fn send_keyboard_input(vk: u16, scan: u16, flags: u32) {
        let input = INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: vk,
                    wScan: scan,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        unsafe {
            SendInput(1, &input, std::mem::size_of::<INPUT>() as i32);
        }
    }

    fn button_flags(button: MouseButton, pressed: bool) -> (u32, u32) {
        match (button, pressed) {
            (MouseButton::Left, true) => (MOUSEEVENTF_LEFTDOWN, 0),
            (MouseButton::Left, false) => (MOUSEEVENTF_LEFTUP, 0),
            (MouseButton::Right, true) => (MOUSEEVENTF_RIGHTDOWN, 0),
            (MouseButton::Right, false) => (MOUSEEVENTF_RIGHTUP, 0),
            (MouseButton::Middle, true) => (MOUSEEVENTF_MIDDLEDOWN, 0),
            (MouseButton::Middle, false) => (MOUSEEVENTF_MIDDLEUP, 0),
            (MouseButton::X1, true) => (MOUSEEVENTF_XDOWN, u32::from(XBUTTON1)),
            (MouseButton::X1, false) => (MOUSEEVENTF_XUP, u32::from(XBUTTON1)),
            (MouseButton::X2, true) => (MOUSEEVENTF_XDOWN, u32::from(XBUTTON2)),
            (MouseButton::X2, false) => (MOUSEEVENTF_XUP, u32::from(XBUTTON2)),
            _ => (0, 0),
        }
    }
}

impl RdpServerInputHandler for Win32InputHandler {
    fn keyboard(&mut self, event: KeyboardEvent) {
        trace!(?event, "RDP keyboard event");
        match event {
            KeyboardEvent::Pressed {
                code,
                extended,
                extended1,
            } => {
                if extended1 && code == 0x1D {
                    Self::send_keyboard_input(VK_PAUSE, 0, 0);
                } else {
                    let mut flags = KEYEVENTF_SCANCODE;
                    if extended {
                        flags |= KEYEVENTF_EXTENDEDKEY;
                    }
                    Self::send_keyboard_input(0, u16::from(code), flags);
                }
            }
            KeyboardEvent::Released {
                code,
                extended,
                extended1,
            } => {
                if extended1 && code == 0x1D {
                    Self::send_keyboard_input(VK_PAUSE, 0, KEYEVENTF_KEYUP);
                } else {
                    let mut flags = KEYEVENTF_SCANCODE | KEYEVENTF_KEYUP;
                    if extended {
                        flags |= KEYEVENTF_EXTENDEDKEY;
                    }
                    Self::send_keyboard_input(0, u16::from(code), flags);
                }
            }
            KeyboardEvent::UnicodePressed(ch) => {
                Self::send_keyboard_input(0, ch, KEYEVENTF_UNICODE);
            }
            KeyboardEvent::UnicodeReleased(ch) => {
                Self::send_keyboard_input(0, ch, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP);
            }
            KeyboardEvent::Synchronize(flags) => {
                trace!(?flags, "Keyboard synchronize flags received");
            }
        }
    }

    fn mouse(&mut self, event: MouseEvent) {
        trace!(?event, "RDP mouse event");
        match event {
            MouseEvent::Move { x, y } => {
                let (dx, dy) = self.map_to_virtual_desktop(x, y);
                Self::send_mouse_input(
                    dx,
                    dy,
                    0,
                    MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE,
                );
            }
            MouseEvent::Button {
                x,
                y,
                button,
                pressed,
            } => {
                let (dx, dy) = self.map_to_virtual_desktop(x, y);
                let (btn_flags, mouse_data) = Self::button_flags(button, pressed);
                if btn_flags != 0 {
                    Self::send_mouse_input(
                        dx,
                        dy,
                        mouse_data,
                        MOUSEEVENTF_ABSOLUTE
                            | MOUSEEVENTF_VIRTUALDESK
                            | MOUSEEVENTF_MOVE
                            | btn_flags,
                    );
                }
            }
            MouseEvent::ButtonRel {
                x,
                y,
                button,
                pressed,
            } => {
                let (btn_flags, mouse_data) = Self::button_flags(button, pressed);
                let move_flag = if x != 0 || y != 0 {
                    MOUSEEVENTF_MOVE
                } else {
                    0
                };
                if (btn_flags | move_flag) != 0 {
                    Self::send_mouse_input(x, y, mouse_data, move_flag | btn_flags);
                }
            }
            MouseEvent::RelMove { x, y } => {
                if x != 0 || y != 0 {
                    Self::send_mouse_input(x, y, 0, MOUSEEVENTF_MOVE);
                }
            }
            MouseEvent::VerticalScroll { value } => {
                if value != 0 {
                    Self::send_mouse_input(0, 0, i32::from(value) as u32, MOUSEEVENTF_WHEEL);
                }
            }
            MouseEvent::HorizontalScroll { value } => {
                if value != 0 {
                    Self::send_mouse_input(0, 0, i32::from(value) as u32, MOUSEEVENTF_HWHEEL);
                }
            }
            MouseEvent::Scroll { x, y } => {
                if y != 0 {
                    Self::send_mouse_input(0, 0, y as u32, MOUSEEVENTF_WHEEL);
                }
                if x != 0 {
                    Self::send_mouse_input(0, 0, x as u32, MOUSEEVENTF_HWHEEL);
                }
            }
            other => {
                trace!(?other, "Unhandled mouse event variant");
            }
        }
    }
}
