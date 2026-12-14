"""What a device's web page says it is: the rules webident.py matches, first match wins.

A rule names regexes (case-insensitive) for a page's title, Server header, auth realm or body; every one it names must match.
Written by hand. Rapid7 Recog (github.com/rapid7/recog, BSD-2-Clause) is a good place to look for more; no Nmap data is used
(its licence does not allow it). Only the rules marked "seen" matched a real page; the rest are unverified, so
keep them narrow: a wrong guess is worse than Unknown. A generic web-server page must match nothing.
"""


def _r(product, vendor, role, title=None, server=None, realm=None, body=None):
    return {"product": product, "vendor": vendor, "role": role,
            "match": {k: v for k, v in (("title", title), ("server", server), ("realm", realm), ("body", body)) if v}}


RULES = [
    # Firewalls
    _r("Palo Alto Networks firewall (PAN-OS)", "paloalto", "firewall", body=r"window\.Pan\.st\b"),                  # seen
    _r("Palo Alto Networks firewall (GlobalProtect)", "paloalto", "firewall", body=r"/global-protect/login\.esp"),  # seen
    _r("Fortinet FortiGate firewall", "fortinet", "firewall", body=r"ftnt-fortinet|FortiToken|fgt_lang"),
    _r("Fortinet FortiGate firewall", "fortinet", "firewall", title=r"^FortiGate"),
    _r("pfSense firewall", "netgate", "firewall", title=r"pfSense"),
    _r("pfSense firewall", "netgate", "firewall", body=r"pfSense is developed|/css/pfSense\.css"),
    _r("OPNsense firewall", "opnsense", "firewall", title=r"OPNsense"),
    _r("OPNsense firewall", "opnsense", "firewall", server=r"^OPNsense"),
    _r("SonicWall firewall", "sonicwall", "firewall", server=r"SonicWALL"),
    _r("SonicWall firewall", "sonicwall", "firewall", title=r"SonicWall"),
    _r("Sophos firewall", "sophos", "firewall", title=r"^Sophos$|Sophos (XG|Firewall|UTM)"),
    _r("Check Point gateway", "checkpoint", "firewall", title=r"Gaia Portal|Check Point"),
    _r("Cisco ASA firewall", "cisco", "firewall", body=r"/\+CSCOE\+/|Cisco ASDM"),
    # Home and small-office routers
    _r("Linksys Wi-Fi router", "linksys", "router", title=r"Linksys"),                                             # seen
    _r("Netgear router", "netgear", "router", realm=r"NETGEAR"),
    _r("Netgear router", "netgear", "router", title=r"NETGEAR Router|Nighthawk"),
    _r("TP-Link router", "tp-link", "router", realm=r"TP-LINK"),
    _r("TP-Link router", "tp-link", "router", title=r"TL-WR\d|Archer [A-Z]+\d|TP-LINK.*Router"),
    _r("ASUS router", "asus", "router", body=r"Main_Login\.asp"),
    _r("ASUS router", "asus", "router", title=r"ASUS (Login|Wireless Router)"),
    _r("D-Link router", "d-link", "router", title=r"D-LINK.*(Router|DIR-\d)"),
    _r("AVM FRITZ!Box router", "avm", "router", title=r"FRITZ!Box"),
    _r("MikroTik RouterOS router", "mikrotik", "router", title=r"RouterOS router configuration page"),
    _r("Ubiquiti EdgeRouter", "ubiquiti", "router", title=r"EdgeOS"),
    _r("OpenWrt router", "openwrt", "router", title=r"LuCI|OpenWrt"),
    # Network gear
    _r("Ubiquiti UniFi controller", "ubiquiti", "controller", title=r"^UniFi (Network|OS)"),
    _r("Ubiquiti airOS radio", "ubiquiti", "access point", title=r"airOS"),
    _r("Cisco Meraki device", "meraki", "access point", title=r"Meraki"),
    _r("Cisco IOS device", "cisco", "router", server=r"^cisco-IOS"),                                               # seen
    _r("Cisco IOS XE device", "cisco", "router", server=r"openresty", body=r"url\s*=\s*'/webui/?'"),                 # seen
    _r("Cisco IOS device", "cisco", "router", realm=r"^level_15_(or_view_)?access"),
    _r("Cisco Small Business switch", "cisco", "switch", title=r"Cisco .*(SG\d{3}|Small Business.*Switch)"),
    _r("Aruba access point", "aruba", "access point", title=r"Aruba (Instant|Networks)"),
    _r("Aruba / HPE switch", "aruba", "switch", server=r"^eHTTP"),
    _r("Juniper device (J-Web)", "juniper", "router", title=r"Juniper Web Device Manager"),
    _r("Netgear switch", "netgear", "switch", title=r"NETGEAR.*(Switch|GS\d{3})"),
    # Hypervisors and server management
    _r("VMware ESXi host", "vmware", "hypervisor", body=r'id="esxui"|ng-app="esxUiApp"|/ui/.*VMware ESXi'),  # seen
    _r("VMware vCenter", "vmware", "server-management", title=r"ID_VC_Welcome|vSphere"),            # seen
    _r("Proxmox VE host", "proxmox", "hypervisor", title=r"Proxmox Virtual Environment"),
    _r("HPE iLO management", "hpe", "server-management", title=r"^iLO( \d)?$|Integrated Lights-?Out"),
    _r("Dell iDRAC management", "dell", "server-management", title=r"iDRAC|Integrated Dell Remote Access"),
    _r("Supermicro IPMI management", "supermicro", "server-management", body=r"ATEN International|Supermicro.*IPMI"),
    # Storage
    _r("Synology NAS", "synology", "nas", title=r"Synology (DiskStation|RackStation)|DiskStation"),
    _r("Synology NAS", "synology", "nas", body=r"SYNO\.SDS"),
    _r("QNAP NAS", "qnap", "nas", title=r"QNAP|QTS"),
    _r("TrueNAS storage", "truenas", "nas", title=r"TrueNAS|FreeNAS"),
    # Smart home, and the Confetti apps themselves
    _r("Philips Hue bridge", "philips", "smart home hub", title=r"^hue personal wireless lighting$"),             # seen
    _r("confetti-topo server", "confetti", "server", title=r"^confetti-topo\b"),                                   # seen
    _r("Confetti Traffic node", "confetti", "server", title=r" - confetti$"),                                      # seen
    _r("Confetti Traffic hub", "confetti", "server", title=r"^Network Connectivity Tester$"),                      # seen
    # Printers, cameras, power
    _r("HP printer", "hp", "printer", server=r"HP HTTP Server|HP-ChaiSOE|HP_Compact_Server"),
    _r("HP printer", "hp", "printer", title=r"HP (LaserJet|Color LaserJet|OfficeJet|DeskJet|ENVY|PageWide)"),
    _r("Brother printer", "brother", "printer", title=r"Brother (HL|MFC|DCP)-"),
    _r("Canon printer", "canon", "printer", server=r"CANON HTTP Server"),
    _r("Epson printer", "epson", "printer", server=r"EPSON_Linux|EPSON HTTP"),
    _r("Hikvision camera", "hikvision", "camera", server=r"App-webs|DNVRS-Webs"),
    _r("Axis camera", "axis", "camera", title=r"^AXIS "),
    _r("APC UPS management", "apc", "ups", title=r"APC .*(Log On|Network Management)"),
]
