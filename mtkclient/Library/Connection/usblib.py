#!/usr/bin/python3
# -*- coding: utf-8 -*-
# (c) B.Kerler 2018-2025 GPLv3 License
import logging
import os
import sys
from queue import Queue
import usb.core  # pyusb
import usb.util
import time
import inspect
import traceback
import array
import usb.backend.libusb0
import usb.backend.libusb1
from struct import pack, calcsize
from enum import Enum
from binascii import hexlify
from ctypes import c_void_p, c_int

from mtkclient.Library.DA.xmlflash.xml_param import max_xml_data_length
from mtkclient.Library.utils import write_object
from mtkclient.Library.Connection.devicehandler import DeviceClass

USB_DIR_OUT = 0  # to device
USB_DIR_IN = 0x80  # to host

# USB types, the second of three bRequestType fields
USB_TYPE_MASK = (0x03 << 5)
USB_TYPE_STANDARD = (0x00 << 5)
USB_TYPE_CLASS = (0x01 << 5)
USB_TYPE_VENDOR = (0x02 << 5)
USB_TYPE_RESERVED = (0x03 << 5)

# USB recipients, the third of three bRequestType fields
USB_RECIP_MASK = 0x1f
USB_RECIP_DEVICE = 0x00
USB_RECIP_INTERFACE = 0x01
USB_RECIP_ENDPOINT = 0x02
USB_RECIP_OTHER = 0x03
# From Wireless USB 1.0
USB_RECIP_PORT = 0x04
USB_RECIP_RPIPE = 0x05

tag = 0


class CdcCmds:
    SEND_ENCAPSULATED_COMMAND = 0x00
    GET_ENCAPSULATED_RESPONSE = 0x01
    SET_COMM_FEATURE = 0x02
    GET_COMM_FEATURE = 0x03
    CLEAR_COMM_FEATURE = 0x04
    SET_AUX_LINE_STATE = 0x10
    SET_HOOK_STATE = 0x11
    PULSE_SETUP = 0x12
    SEND_PULSE = 0x13
    SEND_PULSE_TIME = 0x14
    RING_AUX_JACK = 0x15
    SET_LINE_CODING = 0x20
    GET_LINE_CODING = 0x21
    SET_CONTROL_LINE_STATE = 0x22
    SEND_BREAK = 0x23  # wValue is break time
    SET_RINGER_PARMS = 0x30
    GET_RINGER_PARMS = 0x31
    SET_OPERATION_PARMS = 0x32
    GET_OPERATION_PARMS = 0x33
    SET_LINE_PARMS = 0x34
    GET_LINE_PARMS = 0x35
    DIAL_DIGITS = 0x36
    SET_UNIT_PARAMETER = 0x37
    GET_UNIT_PARAMETER = 0x38
    CLEAR_UNIT_PARAMETER = 0x39
    GET_PROFILE = 0x3A
    SET_ETHERNET_MULTICAST_FILTERS = 0x40
    SET_ETHERNET_POWER_MANAGEMENT_PATTERN_FILTER = 0x41
    GET_ETHERNET_POWER_MANAGEMENT_PATTERN_FILTER = 0x42
    SET_ETHERNET_PACKET_FILTER = 0x43
    GET_ETHERNET_STATISTIC = 0x44
    SET_ATM_DATA_FORMAT = 0x50
    GET_ATM_DEVICE_STATISTICS = 0x51
    SET_ATM_DEFAULT_VC = 0x52
    GET_ATM_VC_STATISTICS = 0x53
    GET_NTB_PARAMETERS = 0x80
    GET_NET_ADDRESS = 0x81
    SET_NET_ADDRESS = 0x82
    GET_NTB_FORMAT = 0x83
    SET_NTB_FORMAT = 0x84
    GET_NTB_INPUT_SIZE = 0x85
    SET_NTB_INPUT_SIZE = 0x86
    GET_MAX_DATAGRAM_SIZE = 0x87
    SET_MAX_DATAGRAM_SIZE = 0x88
    GET_CRC_MODE = 0x89
    SET_CRC_MODE = 0x8A


class UsbTransferError(IOError):
    """The bulk session is unusable; later bulk I/O and reconnect are refused."""


class UsbClass(DeviceClass):
    # Separate engineering limits, not the legacy maxtimeout retry counter.
    # These bound cooperative endpoint calls, not an unresponsive USB backend.
    BULK_TOTAL_TIMEOUT_MS = 120000
    BULK_MAX_CALLS = 65536
    BULK_CHUNK_SIZE = 1048576


    @staticmethod
    def load_windows_dll():
        if os.name == 'nt':
            try:
                # add pygame folder to Windows DLL search paths
                windows_dir = os.path.join(os.path.abspath(os.path.dirname(__file__)), "..", "..", "Windows")
                try:
                    os.add_dll_directory(windows_dir)
                except Exception:
                    pass
                os.environ['PATH'] = windows_dir + ';' + os.environ['PATH']
            except Exception:
                pass
            del windows_dir

    def __init__(self, loglevel=logging.INFO, portconfig=None, devclass=-1):
        super().__init__(loglevel, portconfig, devclass)
        self.load_windows_dll()
        self.connected = False
        self.timeout = 1000
        self._io_failure = None
        self._io_active = False
        self._io_last_time = None
        self.buffer = array.array('B', [0]) * 1048576
        self.vid = None
        self.pid = None
        self.fast = False
        self.stopbits = None
        self.databits = None
        self.interface = None
        self.parity = None
        self.baudrate = None
        self.EP_IN = None
        self.EP_OUT = None
        self.is_serial = False
        self.queue = Queue()
        if sys.platform.startswith('freebsd') or sys.platform.startswith('linux') or sys.platform.startswith('darwin'):
            # A frozen build's own copy first, then the runtime library's names: the bare .so
            # exists only where libusb's development files are installed
            names = ["libusb-1.0.dylib", "libusb-1.0.0.dylib"] if sys.platform.startswith('darwin') \
                else ["libusb-1.0.so.0", "libusb-1.0.so"]
            bundled = getattr(sys, '_MEIPASS', None)
            candidates = [os.path.join(bundled, n) for n in names] if bundled else []
            candidates += names
            if sys.platform.startswith('darwin'):
                candidates += ["/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib"]
            self.backend = None
            for name in candidates:
                self.backend = usb.backend.libusb1.get_backend(find_library=lambda x, n=name: n)
                if self.backend is not None:
                    break
        elif sys.platform.startswith('win32'):
            if calcsize("P") * 8 == 64:
                self.backend = usb.backend.libusb1.get_backend(find_library=lambda x: "libusb-1.0.dll")
            else:
                self.backend = usb.backend.libusb1.get_backend(find_library=lambda x: "libusb32-1.0.dll")
        # MTK_USB_BACKEND=winusb: libusb's own Windows backend, for devices bound to WinUSB,
        # instead of UsbDk
        if self.backend is not None and os.environ.get("MTK_USB_BACKEND", "").lower() != "winusb":
            try:
                self.backend.lib.libusb_set_option.argtypes = [c_void_p, c_int]
                self.backend.lib.libusb_set_option(self.backend.ctx, 1)
            except Exception:
                self.backend = None

    def set_fast_mode(self, enabled):
        self.fast = bool(enabled)

    def verify_data(self, data, pre="RX:"):
        if self.__logger.level == logging.DEBUG:
            frame = inspect.currentframe()
            stack_trace = traceback.format_stack(frame)
            td = []
            for trace in stack_trace:
                if "verify_data" not in trace and "Port" not in trace:
                    td.append(trace)
            self.debug(td[:-1])

        if isinstance(data, bytes) or isinstance(data, bytearray):
            if data[:5] == b"<?xml":
                try:
                    rdata = b""
                    for line in data.split(b"\n"):
                        try:
                            self.debug(pre + line.decode('utf-8'))
                            rdata += line + b"\n"
                        except Exception:
                            v = hexlify(line)
                            self.debug(pre + v.decode('utf-8'))
                    return rdata
                except Exception as err:
                    self.debug(str(err))
                    pass
            if logging.DEBUG >= self.__logger.level:
                self.debug(pre + hexlify(data).decode('utf-8'))
        else:
            if logging.DEBUG >= self.__logger.level:
                self.debug(pre + hexlify(data).decode('utf-8'))
        return data

    def get_interface_count(self):
        if self.vid is not None:
            self.device = usb.core.find(idVendor=self.vid, idProduct=self.pid, backend=self.backend)
            if self.device is None:
                self.debug("Couldn't detect the device. Is it connected ?")
                return False
            try:
                self.device.set_configuration()
            except Exception as err:
                self.debug(str(err))
                pass
            self.configuration = self.device.get_active_configuration()
            self.debug(2, self.configuration)
            return self.configuration.bNumInterfaces
        else:
            self.__logger.error("No device detected. Is it connected ?")
        return 0

    def set_line_coding(self, baudrate=None, parity=0, databits=8, stopbits=1, isFtdi=False):
        sbits = {1: 0, 1.5: 1, 2: 2}
        dbits = {5, 6, 7, 8, 16}
        pmodes = {0, 1, 2, 3, 4}
        brates = {300, 600, 1200, 2400, 4800, 9600, 14400,
                  19200, 28800, 38400, 57600, 115200, 230400, 460800, 921600}

        if stopbits is not None:
            if stopbits not in sbits.keys():
                valid = ", ".join(str(k) for k in sorted(sbits.keys()))
                raise ValueError(f"Valid stopbits are {valid}")
            self.stopbits = stopbits
        else:
            self.stopbits = 0

        if databits is not None:
            if databits not in dbits:
                valid = ", ".join(str(d) for d in sorted(dbits))
                raise ValueError(f"Valid databits are {valid}")
            self.databits = databits
        else:
            self.databits = 0

        if parity is not None:
            if parity not in pmodes:
                valid = ", ".join(str(pm) for pm in sorted(pmodes))
                raise ValueError(f"Valid parity modes are {valid}")
            self.parity = parity
        else:
            self.parity = 0

        if baudrate is not None:
            if baudrate not in brates:
                brs = sorted(brates)
                dif = [abs(br - baudrate) for br in brs]
                best = brs[dif.index(min(dif))]
                raise ValueError(
                    f"Invalid baudrates, nearest valid is {best}")
            self.baudrate = baudrate

        linecode = [
            self.baudrate & 0xff,
            (self.baudrate >> 8) & 0xff,
            (self.baudrate >> 16) & 0xff,
            (self.baudrate >> 24) & 0xff,
            sbits[self.stopbits],
            self.parity,
            self.databits]

        txdir = 0  # 0:OUT, 1:IN
        req_type = 1  # 0:std, 1:class, 2:vendor
        recipient = 1  # 0:device, 1:interface, 2:endpoint, 3:other
        req_type = (txdir << 7) + (req_type << 5) + recipient
        data = bytearray(linecode)
        wIndex = 1 if isFtdi else 0
        try:
            wlen = self.ctrl_transfer(
                req_type, CdcCmds.SET_LINE_CODING,
                data_or_w_length=data, w_index=wIndex)
            self.debug(f"Linecoding set, {wlen}b sent")
        except Exception:
            pass

    def setbreak(self):
        txdir = 0  # 0:OUT, 1:IN
        req_type = 1  # 0:std, 1:class, 2:vendor
        recipient = 1  # 0:device, 1:interface, 2:endpoint, 3:other
        req_type = (txdir << 7) + (req_type << 5) + recipient
        wlen = self.device.ctrl_transfer(
            bm_request_type=req_type, b_request=CdcCmds.SEND_BREAK,
            w_value=0, data_or_w_length=0, w_index=1)
        self.debug(f"Break set, {wlen}b sent")

    def setcontrollinestate(self, rts=None, dtr=None, is_ftdi=False):
        cmds = CdcCmds()
        ctrlstate = (2 if rts else 0) + (1 if dtr else 0)
        if is_ftdi:
            ctrlstate += (1 << 8) if dtr is not None else 0
            ctrlstate += (2 << 8) if rts is not None else 0
        txdir = 0  # 0:OUT, 1:IN
        req_type = 2 if is_ftdi else 1  # 0:std, 1:class, 2:vendor
        # 0:device, 1:interface, 2:endpoint, 3:other
        recipient = 0 if is_ftdi else 1
        req_type = (txdir << 7) + (req_type << 5) + recipient

        try:
            wlen = self.ctrl_transfer(
                bm_request_type=req_type,
                b_request=1 if is_ftdi else cmds.SET_CONTROL_LINE_STATE,
                w_value=ctrlstate,
                w_index=1 if is_ftdi else 0,
                data_or_w_length=0)
            self.debug(f"Linecoding set, {wlen}b sent")
        except Exception:
            pass

    def flush(self):
        return

    def connect(self, ep_in=-1, ep_out=-1, devclass=0x2):
        self.check_io()
        if self.connected:
            self.close()
            self.connected = False
        self.device = None
        self.EP_OUT = None
        self.EP_IN = None
        devices = usb.core.find(find_all=True, bDeviceClass=devclass, backend=self.backend)
        for dev in list(filter(lambda x: x.idVendor in [0x0E8D, 0x1004, 0x22d9, 0x0FCE], devices)):
            if dev.idVendor in self.portconfig and dev.idProduct in self.portconfig[dev.idVendor]:
                self.device = dev
                self.vid = dev.idVendor
                self.pid = dev.idProduct
                self.interface = self.portconfig[dev.idVendor][dev.idProduct]
                break
        if self.device is None:
            self.debug("Couldn't detect the device. Is it connected ?")
            return False
        try:
            self.configuration = self.device.get_active_configuration()
        except usb.core.USBError as e:
            if e.strerror == "Configuration not set":
                self.device.set_configuration()
                self.configuration = self.device.get_active_configuration()
            if e.errno == 13:
                self.backend = usb.backend.libusb0.get_backend()
                self.device = usb.core.find(idVendor=self.vid, idProduct=self.pid, backend=self.backend)
        if self.configuration is None:
            self.error("Couldn't get device configuration.")
            return False
        if self.interface == -1:
            for interfacenum in range(0, self.configuration.bNumInterfaces):
                itf = usb.util.find_descriptor(self.configuration, bInterfaceNumber=interfacenum)
                if self.devclass != -1:
                    if itf.bInterfaceClass == self.devclass:  # MassStorage
                        self.interface = interfacenum
                        break
                else:
                    self.interface = interfacenum
                    break

        self.debug(self.configuration)
        if self.interface > self.configuration.bNumInterfaces:
            print("Invalid interface, max number is %d" % self.configuration.bNumInterfaces)
            return False

        if self.interface != -1:
            itf = usb.util.find_descriptor(self.configuration, bInterfaceNumber=self.interface)
            try:
                if self.device.is_kernel_driver_active(0):
                    self.debug("Detaching kernel driver")
                    self.device.detach_kernel_driver(0)
            except Exception as err:
                self.debug(f"No kernel driver supported: {str(err)}")
            try:
                usb.util.claim_interface(self.device, 0)
            except Exception:
                pass

            self.debug(self.configuration)
            try:
                if self.device.is_kernel_driver_active(self.interface):
                    self.debug("Detaching kernel driver")
                    self.device.detach_kernel_driver(self.interface)
            except Exception as err:
                self.debug(f"No kernel driver supported: {str(err)}")
            try:
                if self.interface != 0:
                    usb.util.claim_interface(self.device, self.interface)
            except Exception:
                return False

            self.EP_OUT = ep_out
            self.EP_IN = ep_in
            if ep_out == -1:
                self.EP_OUT = usb.util.find_descriptor(itf,
                                                       # match the first OUT endpoint
                                                       custom_match=lambda xe:
                                                       usb.util.endpoint_direction(xe.bEndpointAddress) ==
                                                       usb.util.ENDPOINT_OUT)
            if ep_in == -1:
                self.EP_IN = usb.util.find_descriptor(itf,
                                                      # match the first OUT endpoint
                                                      custom_match=lambda xe:
                                                      usb.util.endpoint_direction(xe.bEndpointAddress) ==
                                                      usb.util.ENDPOINT_IN)
            self.connected = True
            return True
        print("Couldn't find CDC interface. Aborting.")
        self.connected = False
        return False

    def close(self, reset=False):
        # An unknown transfer must not trigger an automatic device reset.
        # Releasing host resources does not clear the failure latch.
        if self._io_active:
            self._io_fail("close during active bulk transfer")
        if self.connected:
            failed = self._io_failure is not None
            try:
                if reset and not failed:
                    self.device.reset()
                if not failed:
                    try:
                        if not self.device.is_kernel_driver_active(self.interface):
                            self.device.attach_kernel_driver(0)
                    except Exception:
                        pass
            except Exception as err:
                self.info(str(err))
            finally:
                try:
                    usb.util.dispose_resources(self.device)
                finally:
                    self.device = None
                    self.EP_OUT = None
                    self.EP_IN = None
                    self.connected = False
            if reset and not failed:
                time.sleep(2)

    def check_io(self):
        """Guard one serialized owner; this is not a concurrency primitive."""
        if self._io_failure is not None:
            raise UsbTransferError(self._io_failure)
        if self._io_active:
            self._io_fail("reentrant bulk operation")

    def _io_fail(self, reason):
        if self._io_failure is None:
            self._io_failure = reason
        raise UsbTransferError(self._io_failure)

    def _io_now(self):
        value = time.monotonic_ns()
        if self._io_failure is not None:
            raise UsbTransferError(self._io_failure)
        if (type(value) is not int or value < 0 or
                self._io_last_time is not None and value < self._io_last_time):
            self._io_fail("invalid monotonic clock")
        self._io_last_time = value
        return value

    def _bulk_transfer(self, operation, value, packet_size, short_read=False):
        self.check_io()
        self._io_active = True
        done = calls = 0
        wanted = 0
        pending = False
        try:
            if operation == "write":
                if type(value) is str:
                    value = value.encode('utf-8')
                elif type(value) is bytearray:
                    value = bytes(value)
                elif type(value) is array.array and value.typecode == 'B':
                    value = value.tobytes()
                elif type(value) is memoryview and value.ndim == 1 and value.format == 'B':
                    value = value.tobytes()
                elif type(value) in (list, tuple):
                    if any(type(v) is not int or not 0 <= v <= 255 for v in value):
                        self._io_fail("write sequence must contain byte integers")
                    value = bytes(value)
                if type(value) is not bytes:
                    self._io_fail("unsupported write buffer")
                wanted = len(value)
            else:
                if type(value) is not int or value < 0:
                    self._io_fail("read length must be a nonnegative integer")
                wanted = value
            for number in (packet_size, self.timeout, self.BULK_TOTAL_TIMEOUT_MS,
                           self.BULK_MAX_CALLS, self.BULK_CHUNK_SIZE):
                if type(number) is not int or number <= 0:
                    self._io_fail("bulk limits must be positive integers")
            # PyUSB/libusb timeout is an unsigned millisecond value; never 0.
            if self.timeout > 0xffffffff:
                self._io_fail("bulk timeout exceeds the USB API range")
            if not self.queue.empty():
                self._io_fail("unconsumed legacy read queue")
            deadline = self._io_now() + self.BULK_TOTAL_TIMEOUT_MS * 1000000
            result = bytearray()
            # An explicit empty write is one intentional zero-length packet.
            while done < wanted or operation == "write" and wanted == 0 and calls == 0:
                if calls >= self.BULK_MAX_CALLS:
                    self._io_fail("bulk endpoint call budget exhausted")
                started = self._io_now()
                timeout = min(self.timeout, (deadline - started) // 1000000)
                if timeout < 1:
                    self._io_fail("bulk deadline has no complete timeout millisecond")
                size = min(packet_size, self.BULK_CHUNK_SIZE, wanted - done)
                calls += 1
                pending = True
                if operation == "write":
                    raw = self.EP_OUT.write(value[done:done + size], timeout=timeout)
                elif self.fast:
                    # The buffer must match the final remainder, not the first packet.
                    buf = array.array('B', [0]) * size
                    raw = self.EP_IN.read(buf, timeout=timeout)
                else:
                    raw = self.EP_IN.read(size, timeout=timeout)
                if self._io_failure is not None:
                    raise UsbTransferError(self._io_failure)
                if operation == "write" or self.fast:
                    if type(raw) is not int or not 0 <= raw <= size:
                        self._io_fail("invalid bulk transfer count")
                    count = raw
                    data = buf[:count] if operation == "read" else None
                else:
                    if not (type(raw) in (bytes, bytearray) or
                            type(raw) is array.array and raw.typecode == 'B'):
                        self._io_fail("invalid bulk read buffer")
                    count = len(raw)
                    if count > size:
                        self._io_fail("overlong bulk read buffer")
                    data = raw
                # Exact reads may cross a successful ZLP; it consumes the same
                # call/deadline budget. Short-read mode still terminates below.
                if count == 0 and size != 0 and operation == "write":
                    self._io_fail("bulk transfer made no progress")
                done += count
                pending = False
                if operation == "read":
                    result.extend(data)
                finished = self._io_now()
                if finished >= deadline or finished >= started + timeout * 1000000:
                    self._io_fail("bulk observed completion reached its deadline")
                if operation == "read" and short_read and count < size:
                    break
            if operation == "write":
                self.verify_data(value, "TX:")
                if self._io_failure is not None:
                    raise UsbTransferError(self._io_failure)
                return True
            if self.loglevel == logging.DEBUG:
                self.verify_data(result, "RX:")
                if self._io_failure is not None:
                    raise UsbTransferError(self._io_failure)
            return result
        except BaseException as exc:
            # No retry after an exception: the device may have received a prefix.
            # Preserve the outer operation's progress even if a nested callback
            # first latched the error and then swallowed its exception.
            reason = self._io_failure or str(exc) or type(exc).__name__
            self._io_failure = (f"{operation} failed: acknowledged {done}/{wanted} bytes, "
                                f"{calls} endpoint calls, current count unknown={pending}; {reason}")
            if not isinstance(exc, Exception):
                raise
            raise UsbTransferError(self._io_failure) from exc
        finally:
            self._io_active = False

    def write(self, command, pktsize=None):
        self.check_io()
        if pktsize is None:
            pktsize = self.EP_OUT.wMaxPacketSize
        return self._bulk_transfer("write", command, pktsize)

    def get_read_packetsize(self):
        return self.EP_IN.wMaxPacketSize

    def get_write_packetsize(self):
        return self.EP_OUT.wMaxPacketSize

    def usbread(self, resplen=None, maxtimeout=100, w_max_packet_size=None):
        self.check_io()
        # maxtimeout was a retry counter, not milliseconds. Nonnegative values
        # select exact reads; -1 retains the documented short-read behavior.
        # Exceptions are never retried. The named bulk limits control deadlines.
        if type(maxtimeout) is not int or maxtimeout < -1:
            self._io_fail("invalid legacy read mode")
        if resplen is None:
            resplen = self.maxsize
        if w_max_packet_size is None:
            w_max_packet_size = self.EP_IN.wMaxPacketSize
        return self._bulk_transfer("read", resplen, w_max_packet_size, maxtimeout == -1)

    def usbxmlread(self, maxtimeout=100):
        self.check_io()
        res = bytearray()
        timeout = 0
        loglevel = self.loglevel
        epr = self.EP_IN.read
        w_max_packet_size = self.EP_IN.wMaxPacketSize
        extend = res.extend
        buffer = None
        if self.fast:
            buffer = self.buffer[:w_max_packet_size]
        while len(res) < max_xml_data_length:
            try:
                if self.fast:
                    rlen = epr(buffer, timeout)
                    extend(buffer[:rlen])
                else:
                    extend(epr(w_max_packet_size))
            except usb.core.USBError as e:
                error = str(e.strerror)
                if "timed out" in error:
                    self.debug("Timed out")
                    if timeout == maxtimeout:
                        return b""
                    timeout += 1
                    pass
                elif "Overflow" in error:
                    self.error("USB Overflow")
                    return b""
                else:
                    self.info(repr(e))
                    return b""
            if res[-1] == b"\x00":
                break

        if loglevel == logging.DEBUG:
            self.debug("USB " + inspect.currentframe().f_back.f_code.co_name + ": length(" + hex(len(res)) + ")")
            if self.loglevel == logging.DEBUG:
                self.verify_data(res, "RX:")
        return res

    def ctrl_transfer(self, bm_request_type, b_request, w_value=0, w_index=0, data_or_w_length=None):
        ret = self.device.ctrl_transfer(bmRequestType=bm_request_type, bRequest=b_request,
                                        wValue=w_value, wIndex=w_index,
                                        data_or_wLength=data_or_w_length)
        return ret[0] | (ret[1] << 8)

    class DeviceClass:
        vid = 0
        pid = 0

        def __init__(self, vid, pid):
            self.vid = vid
            self.pid = pid

    def detectdevices(self):
        dev = usb.core.find(find_all=True, backend=self.backend)
        ids = [self.DeviceClass(cfg.idVendor, cfg.idProduct) for cfg in dev]
        return ids

    def usbwrite(self, data, pktsize=None):
        self.check_io()
        if pktsize is None:
            # Keep one-call framing for ordinary packets and intentional ZLPs.
            # Conversion and logical-size validation happen in _bulk_transfer.
            pktsize = self.BULK_CHUNK_SIZE
        return self.write(data, pktsize)

    def usbreadwrite(self, data, resplen):
        self.usbwrite(data)  # size
        # port->flush()
        res = self.usbread(resplen)
        return res


class ScsiCmds(Enum):
    SC_TEST_UNIT_READY = 0x00,
    SC_REQUEST_SENSE = 0x03,
    SC_FORMAT_UNIT = 0x04,
    SC_READ_6 = 0x08,
    SC_WRITE_6 = 0x0a,
    SC_INQUIRY = 0x12,
    SC_MODE_SELECT_6 = 0x15,
    SC_RESERVE = 0x16,
    SC_RELEASE = 0x17,
    SC_MODE_SENSE_6 = 0x1a,
    SC_START_STOP_UNIT = 0x1b,
    SC_SEND_DIAGNOSTIC = 0x1d,
    SC_PREVENT_ALLOW_MEDIUM_REMOVAL = 0x1e,
    SC_READ_FORMAT_CAPACITIES = 0x23,
    SC_READ_CAPACITY = 0x25,
    SC_WRITE_10 = 0x2a,
    SC_VERIFY = 0x2f,
    SC_READ_10 = 0x28,
    SC_SYNCHRONIZE_CACHE = 0x35,
    SC_READ_TOC = 0x43,
    SC_READ_HEADER = 0x44,
    SC_MODE_SELECT_10 = 0x55,
    SC_MODE_SENSE_10 = 0x5a,
    SC_READ_12 = 0xa8,
    SC_WRITE_12 = 0xaa,
    SC_PASCAL_MODE = 0xff


command_block_wrapper = [
    ('dCBWSignature', '4s'),
    ('dCBWTag', 'I'),
    ('dCBWDataTransferLength', 'I'),
    ('bmCBWFlags', 'B'),
    ('bCBWLUN', 'B'),
    ('bCBWCBLength', 'B'),
    ('CBWCB', '16s'),
]
command_block_wrapper_len = 31

command_status_wrapper = [
    ('dCSWSignature', '4s'),
    ('dCSWTag', 'I'),
    ('dCSWDataResidue', 'I'),
    ('bCSWStatus', 'B')
]
command_status_wrapper_len = 13


class Scsi:
    """
    FIHTDC, PCtool
    """
    SC_READ_NV = 0xf0
    SC_SWITCH_STATUS = 0xf1
    SC_SWITCH_PORT = 0xf2
    SC_MODEM_STATUS = 0xf4
    SC_SHOW_PORT = 0xf5
    SC_MODEM_DISCONNECT = 0xf6
    SC_MODEM_CONNECT = 0xf7
    SC_DIAG_RUT = 0xf8
    SC_READ_BATTERY = 0xf9
    SC_READ_IMAGE = 0xfa
    SC_ENABLE_ALL_PORT = 0xfd
    SC_MASS_STORGE = 0xfe
    SC_ENTER_DOWNLOADMODE = 0xff
    SC_ENTER_FTMMODE = 0xe0
    SC_SWITCH_ROOT = 0xe1
    """
    //Div2-5-3-Peripheral-LL-ADB_ROOT-00+/* } FIHTDC, PCtool */
    //StevenCPHuang 2011/08/12 porting base on 1050 --
    //StevenCPHuang_20110820,add Moto's mode switch cmd to support PID switch function ++
    """
    SC_MODE_SWITCH = 0xD6

    # /StevenCPHuang_20110820,add Moto's mode switch cmd to support PID switch function --

    def __init__(self, loglevel=logging.INFO, vid=None, pid=None, interface=-1):
        self.vid = vid
        self.pid = pid
        self.interface = interface
        self.ctrlinterface = None
        self.Debug = False
        self.usb = None
        self.loglevel = loglevel

    def connect(self):
        self.usb = UsbClass(loglevel=self.loglevel, portconfig=[self.vid, self.pid, self.interface], devclass=8)
        if self.usb.connect():
            self.usb.connected = True
            return True
        return False

    # htcadb = "55534243123456780002000080000616687463800100000000000000000000";
    # Len 0x6, Command 0x16, "HTC" 01 = Enable, 02 = Disable
    def send_mass_storage_command(self, lun, cdb, direction, data_length):
        global tag
        cmd = cdb[0]
        if 0 <= cmd < 0x20:
            cdb_len = 6
        elif 0x20 <= cmd < 0x60:
            cdb_len = 10
        elif 0x60 <= cmd < 0x80:
            cdb_len = 0
        elif 0x80 <= cmd < 0xA0:
            cdb_len = 16
        elif 0xA0 <= cmd < 0xC0:
            cdb_len = 12
        else:
            cdb_len = 6

        if len(cdb) != cdb_len:
            print("Error, cdb length doesn't fit allowed cbw packet length")
            return 0

        if (cdb_len == 0) or (cdb_len > command_block_wrapper_len):
            print("Error, invalid data packet length, should be max of 31 bytes.")
            return 0
        else:
            data = write_object(command_block_wrapper, b"USBC", tag, data_length, direction, lun, cdb_len, cdb)[
                'raw_data']
            if len(data) != 31:
                print("Error, invalid data packet length, should be 31 bytes, but length is %d" % len(data))
                return 0
            tag += 1
            self.usb.write(data, 31)
        return tag

    def send_htc_adbenable(self):
        # do_reserve from f_mass_storage.c
        print("Sending HTC adb enable command")
        common_cmnd = b"\x16htc\x80\x01"  # reserve_cmd + 'htc' + len + flag
        '''
        Flag values:
            1: Enable adb daemon from mass_storage
            2: Disable adb daemon from mass_storage
            3: cancel unmount BAP cdrom
            4: cancel unmount HSM rom
        '''
        lun = 0
        datasize = common_cmnd[4]
        timeout = 5000
        ret_tag = self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, datasize)
        ret_tag += self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, datasize)
        if datasize > 0:
            data = self.usb.read(datasize, timeout)
            print(f"DATA: {hexlify(data).decode('utf-8')}")
        print("Sent HTC adb enable command")

    def send_htc_ums_adbenable(self):  # HTC10
        # ums_ctrlrequest from f_mass_storage.c
        print("Sending HTC ums adb enable command")
        brequesttype = USB_DIR_IN | USB_TYPE_VENDOR | USB_RECIP_DEVICE
        brequest = 0xa0
        wvalue = 1
        '''
        wValue:
            0: Disable adb daemon
            1: Enable adb daemon
        '''
        windex = 0
        w_length = 1
        ret = self.usb.ctrl_transfer(brequesttype, brequest, wvalue, windex, w_length)
        print("Sent HTC ums adb enable command: %x" % ret)

    def send_zte_adbenable(self):  # zte blade
        common_cmnd = b"\x86zte\x80\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"  # reserve_cmd + 'zte' + len + flag
        common_cmnd2 = b"\x86zte\x80\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"  # reserve_cmd + 'zte' + len + flag
        '''
        Flag values:
            0: disable adbd ---for 736T
            1: enable adbd ---for 736T
            2: disable adbd ---for All except 736T
            3: enable adbd ---for All except 736T
        '''
        lun = 0
        datasize = common_cmnd[4]
        timeout = 5000
        ret_tag = self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, datasize)
        ret_tag += self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, datasize)
        ret_tag = self.send_mass_storage_command(lun, common_cmnd2, USB_DIR_IN, datasize)
        ret_tag += self.send_mass_storage_command(lun, common_cmnd2, USB_DIR_IN, datasize)
        if datasize > 0:
            data = self.usb.read(datasize, timeout)
            print(f"DATA: {hexlify(data).decode('utf-8')}")
        print("Send HTC adb enable command")

    def send_fih_adbenable(self):  # motorola xt560, nokia 3.1, #f_mass_storage.c
        if self.usb.connect():
            print("Sending FIH adb enable command")
            datasize = 0x24
            # reserve_cmd + 'FI' + flag + len + none
            common_cmnd = bytes([self.SC_SWITCH_PORT]) + b"FI1" + pack("<H", datasize)
            '''
            Flag values:
                common_cmnd[3]->1: Enable adb daemon from mass_storage
                common_cmnd[3]->0: Disable adb daemon from mass_storage
            '''
            lun = 0
            # datasize=common_cmnd[4]
            timeout = 5000
            ret_tag = None
            ret_tag += self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, 0x600)
            # ret_tag+=self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, 0x600)
            if datasize > 0:
                data = self.usb.read(datasize, timeout)
                print(f"DATA: {hexlify(data).decode('utf-8')}")
            print("Sent FIH adb enable command")
            self.usb.close()

    def send_alcatel_adbenable(self):  # Alcatel MW41
        if self.usb.connect():
            print("Sending alcatel adb enable command")
            datasize = 0x24
            common_cmnd = b"\x16\xf9\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            lun = 0
            timeout = 5000
            # ret_tag =
            self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, 0x600)
            if datasize > 0:
                data = self.usb.read(datasize, timeout)
                print(f"DATA: {hexlify(data).decode('utf-8')}")
            print("Sent alcatel adb enable command")
            self.usb.close()

    def send_fih_root(self):
        # motorola xt560, nokia 3.1, huawei u8850, huawei Ideos X6,
        # lenovo s2109, triumph M410, viewpad 7, #f_mass_storage.c
        if self.usb.connect():
            print("Sending FIH root command")
            datasize = 0x24
            # reserve_cmd + 'FIH' + len + flag + none
            common_cmnd = bytes([self.SC_SWITCH_ROOT]) + b"FIH" + pack("<H", datasize)
            lun = 0
            # datasize = common_cmnd[4]
            timeout = 5000
            ret_tag = self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, 0x600)
            ret_tag += self.send_mass_storage_command(lun, common_cmnd, USB_DIR_IN, 0x600)
            if datasize > 0:
                data = self.usb.read(datasize, timeout)
                print(f"DATA: {hexlify(data).decode('utf-8')}")
            print("Sent FIH root command")
            self.usb.close()

    def close(self):
        self.usb.close()
        return True
