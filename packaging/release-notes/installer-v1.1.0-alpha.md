An alpha for Windows users whose installer found the r1 but could not connect to it.

- Windows: the installer now sets Windows' own WinUSB driver for the r1, the set-up that Zadig makes, instead of installing UsbDk. One permission prompt, nothing to download, no restart. An installed UsbDk can stay; it is no longer used
- If Windows had already put another driver on the r1, the installer replaces it, and offers the set-up again whenever that happens
- Tools that expect a MediaTek serial port will not see the r1 until its driver is changed back in Device Manager

Linux and macOS are unchanged from 1.0.1.
