"""Local-only startup assistant."""
import socket
from ipaddress import IPv4Address


HOST = str(IPv4Address(socket.INADDR_LOOPBACK))
