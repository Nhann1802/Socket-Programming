import socket
import threading
import time
import ipaddress
import os
import subprocess
import re
from typing import Callable, Optional
from config import (
    DEFAULT_UDP_PORT,
    DEFAULT_BROADCAST_IP,
    HEARTBEAT_INTERVAL,
    get_local_ip,
)
from network.protocol import encode_hello


def _discover_windows_interfaces() -> set:
    interfaces = set()
    try:
        result = subprocess.run(
            ["ipconfig"], capture_output=True, text=True, timeout=3,
            check=False, encoding="oem", errors="replace",
        )
        current_ip = None
        for line in result.stdout.splitlines():
            ip_match = re.search(r"IPv4[^:]*:\s*([0-9.]+)", line, re.I)
            mask_match = re.search(r"Subnet Mask[^:]*:\s*([0-9.]+)", line, re.I)
            if ip_match:
                current_ip = ip_match.group(1)
            elif mask_match and current_ip:
                try:
                    interface = ipaddress.IPv4Interface(f"{current_ip}/{mask_match.group(1)}")
                    if interface.network.prefixlen < 32 and not interface.ip.is_loopback and not interface.ip.is_link_local:
                        interfaces.add((str(interface.ip), str(interface.network.broadcast_address)))
                except ValueError:
                    pass
                current_ip = None
    except (OSError, subprocess.SubprocessError):
        pass
    return interfaces


def _discover_posix_interfaces() -> set:
    """
    Discovers active IPv4 interfaces and subnet broadcast addresses on Linux/Ubuntu
    (`ip -4 -o addr show`) and macOS/BSD (`ifconfig`).
    """
    interfaces = set()

    # 1. Linux (Ubuntu, Debian, Arch, WSL...): `ip -4 -o addr show`
    try:
        result = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3,
            check=False, errors="replace",
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                m = re.match(r"^\d+:\s+(\S+)\s+inet\s+([0-9.]+/\d+)(?:.*?\bbrd\s+([0-9.]+))?", line)
                if not m:
                    continue
                iface_name, cidr, brd = m.group(1), m.group(2), m.group(3)
                if iface_name == "lo":
                    continue
                try:
                    interface = ipaddress.IPv4Interface(cidr)
                    if interface.network.prefixlen < 32 and not interface.ip.is_loopback and not interface.ip.is_link_local:
                        target_brd = brd or str(interface.network.broadcast_address)
                        interfaces.add((str(interface.ip), target_brd))
                except ValueError:
                    pass
    except (OSError, subprocess.SubprocessError):
        pass

    if interfaces:
        return interfaces

    # 2. macOS / BSD / older Linux fallback: `ifconfig`
    try:
        result = subprocess.run(
            ["ifconfig"], capture_output=True, text=True, timeout=3,
            check=False, errors="replace",
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                m_ip = re.search(r"\binet\s+(?:addr:)?([0-9.]+)", line)
                if not m_ip:
                    continue
                ip_str = m_ip.group(1)
                try:
                    ip_obj = ipaddress.IPv4Address(ip_str)
                    if ip_obj.is_loopback or ip_obj.is_link_local:
                        continue
                    m_brd = re.search(r"\b(?:broadcast|Bcast:?)\s*([0-9.]+)", line, re.I)
                    if m_brd:
                        interfaces.add((ip_str, m_brd.group(1)))
                        continue
                    m_mask = re.search(r"\b(?:netmask|Mask:?)\s*(0x[0-9a-fA-F]+|[0-9.]+)", line, re.I)
                    if m_mask:
                        mask_val = m_mask.group(1)
                        mask_str = str(ipaddress.IPv4Address(int(mask_val, 16))) if mask_val.lower().startswith("0x") else mask_val
                        interface = ipaddress.IPv4Interface(f"{ip_str}/{mask_str}")
                        if interface.network.prefixlen < 32:
                            interfaces.add((ip_str, str(interface.network.broadcast_address)))
                except ValueError:
                    pass
    except (OSError, subprocess.SubprocessError):
        pass

    return interfaces


def get_broadcast_interfaces(primary_ip: str = "") -> list:
    """
    Returns (local IPv4, subnet broadcast) pairs for active adapters on Windows, Linux, and macOS.
    """
    if os.name == "nt":
        interfaces = _discover_windows_interfaces()
    else:
        interfaces = _discover_posix_interfaces()

    # Final fallback when OS CLI utilities are unavailable.
    if not interfaces:
        try:
            local_ip = get_local_ip()
            if local_ip and not local_ip.startswith(("127.")):
                interfaces.add((local_ip, DEFAULT_BROADCAST_IP))
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith(("127.", "169.254.")):
                    interfaces.add((ip, DEFAULT_BROADCAST_IP))
        except OSError:
            pass
    if primary_ip and primary_ip != "255.255.255.255":
        if primary_ip.startswith("127."):
            interfaces = {("127.0.0.1", primary_ip)}
        else:
            interfaces = {(ip, primary_ip) for ip, _ in interfaces}
            if not interfaces:
                interfaces.add(("0.0.0.0", primary_ip))
    else:
        # Always include loopback broadcast so multiple local instances discover each other
        # even when offline or when a Wi-Fi adapter does not loop back broadcasts.
        interfaces.add(("127.0.0.1", "127.255.255.255"))
    return sorted(interfaces)


def get_broadcast_destinations(primary_ip: str) -> set:
    """Compatibility helper returning broadcast destinations only."""
    return {destination for _, destination in get_broadcast_interfaces(primary_ip)}


class UDPBroadcaster:
    """
    Periodically transmits presence announcements (HELLO packets) over UDP broadcast.
    """
    def __init__(
        self,
        name: str,
        tcp_port: int,
        status_provider: Optional[Callable[[], str]] = None,
        broadcast_ip: str = DEFAULT_BROADCAST_IP,
        udp_port: int = DEFAULT_UDP_PORT,
        interval: float = HEARTBEAT_INTERVAL,
    ):
        self.name = name
        self.tcp_port = tcp_port
        self.status_provider = status_provider or (lambda: "online")
        self.broadcast_ip = broadcast_ip
        self.udp_port = udp_port
        self.interval = interval

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sockets = []

    def start(self) -> None:
        """Initializes UDP broadcast socket and starts sender thread."""
        if self._thread and self._thread.is_alive():
            return

        for local_ip, destination in get_broadcast_interfaces(self.broadcast_ip):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((local_ip, 0))
                self._sockets.append((sock, destination))
            except OSError:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="UDPBroadcaster", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signals broadcaster to terminate and waits for thread exit."""
        self._stop_event.set()
        for sock, _ in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        self._sockets.clear()

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
            self._thread = None

    def _run_loop(self) -> None:
        """Main loop: broadcasts presence immediately on start, then at fixed intervals."""
        while not self._stop_event.is_set():
            try:
                current_status = self.status_provider()
                packet = encode_hello(self.name, self.tcp_port, current_status)
                for sock, target_ip in self._sockets:
                    try:
                        sock.sendto(packet, (target_ip, self.udp_port))
                    except OSError:
                        pass
            except Exception:
                pass

            # Wait for interval or instant wakeup on stop
            if self._stop_event.wait(self.interval):
                break
