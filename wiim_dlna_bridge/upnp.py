"""Small UPnP AV v1 MediaRenderer descriptor and SSDP responder."""
import asyncio
import socket
from xml.sax.saxutils import escape

GROUP = "239.255.255.250"
DEVICE = "urn:schemas-upnp-org:device:MediaRenderer:1"
SERVICES = {k: "urn:schemas-upnp-org:service:" + k + ":1" for k in
            ("AVTransport", "RenderingControl", "ConnectionManager")}
# action: (input argument names and types, output argument names and types)
ACTIONS = {
    "AVTransport": {
        "SetAVTransportURI": ("InstanceID CurrentURI CurrentURIMetaData", ""),
        "GetMediaInfo": ("InstanceID", "NrTracks MediaDuration CurrentURI CurrentURIMetaData NextURI NextURIMetaData PlayMedium RecordMedium WriteStatus"),
        "GetTransportInfo": ("InstanceID", "CurrentTransportState CurrentTransportStatus CurrentSpeed"),
        "GetPositionInfo": ("InstanceID", "Track TrackDuration TrackMetaData TrackURI RelTime AbsTime RelCount AbsCount"),
        "GetDeviceCapabilities": ("InstanceID", "PlayMedia RecMedia RecQualityModes"),
        "GetTransportSettings": ("InstanceID", "PlayMode RecQualityMode"),
        "GetCurrentTransportActions": ("InstanceID", "Actions"),
        "Play": ("InstanceID Speed", ""), "Stop": ("InstanceID", ""),
        "Pause": ("InstanceID", ""),
    },
    "RenderingControl": {
        "ListPresets": ("InstanceID", "CurrentPresetNameList"),
        "GetVolume": ("InstanceID Channel", "CurrentVolume"),
        "SetVolume": ("InstanceID Channel DesiredVolume", ""),
        "GetMute": ("InstanceID Channel", "CurrentMute"),
    },
    "ConnectionManager": {
        "GetProtocolInfo": ("", "Source Sink"),
        "GetCurrentConnectionIDs": ("", "ConnectionIDs"),
        "GetCurrentConnectionInfo": ("ConnectionID", "RcsID AVTransportID ProtocolInfo PeerConnectionManager PeerConnectionID Direction Status"),
    },
}
SINK = ",".join("http-get:*:" + mime + ":*" for mime in
                ("audio/mpeg","audio/flac","audio/x-flac","audio/wav","audio/x-wav",
                 "audio/L16","audio/aac","audio/mp4","audio/x-ms-wma","audio/ogg"))
# UPnP SCPD: standard argument to state-variable mappings.
STATE = {
    "InstanceID":("A_ARG_TYPE_InstanceID","ui4"), "CurrentURI":("AVTransportURI","string"),
    "CurrentURIMetaData":("AVTransportURIMetaData","string"),
    "CurrentTransportState":("TransportState","string"), "CurrentTransportStatus":("TransportStatus","string"),
    "CurrentSpeed":("TransportPlaySpeed","string"), "Speed":("TransportPlaySpeed","string"),
    "NrTracks":("NumberOfTracks","ui4"), "Track":("CurrentTrack","ui4"),
    "MediaDuration":("CurrentMediaDuration","string"), "TrackDuration":("CurrentTrackDuration","string"),
    "TrackMetaData":("CurrentTrackMetaData","string"), "TrackURI":("CurrentTrackURI","string"),
    "RelTime":("RelativeTimePosition","string"), "AbsTime":("AbsoluteTimePosition","string"),
    "RelCount":("RelativeCounterPosition","i4"), "AbsCount":("AbsoluteCounterPosition","i4"),
    "NextURI":("NextAVTransportURI","string"), "NextURIMetaData":("NextAVTransportURIMetaData","string"),
    "PlayMedium":("PlaybackStorageMedium","string"), "RecordMedium":("RecordStorageMedium","string"),
    "WriteStatus":("RecordMediumWriteStatus","string"), "PlayMedia":("PossiblePlaybackStorageMedia","string"),
    "RecMedia":("PossibleRecordStorageMedia","string"), "RecQualityModes":("PossibleRecordQualityModes","string"),
    "PlayMode":("CurrentPlayMode","string"), "RecQualityMode":("CurrentRecordQualityMode","string"),
    "Actions":("CurrentTransportActions","string"), "Channel":("A_ARG_TYPE_Channel","string"),
    "CurrentVolume":("Volume","ui2"), "DesiredVolume":("Volume","ui2"), "CurrentMute":("Mute","boolean"),
    "CurrentPresetNameList":("PresetNameList","string"), "Source":("SourceProtocolInfo","string"),
    "Sink":("SinkProtocolInfo","string"), "ConnectionIDs":("CurrentConnectionIDs","string"),
    "ConnectionID":("A_ARG_TYPE_ConnectionID","i4"), "RcsID":("A_ARG_TYPE_RcsID","i4"),
    "AVTransportID":("A_ARG_TYPE_AVTransportID","i4"), "ProtocolInfo":("A_ARG_TYPE_ProtocolInfo","string"),
    "PeerConnectionManager":("A_ARG_TYPE_ConnectionManager","string"), "PeerConnectionID":("A_ARG_TYPE_ConnectionID","i4"),
    "Direction":("A_ARG_TYPE_Direction","string"), "Status":("A_ARG_TYPE_ConnectionStatus","string"),
}
def descriptor(name, udn):
    services = "".join(f"<service><serviceType>{v}</serviceType><serviceId>urn:upnp-org:serviceId:{k}</serviceId><SCPDURL>/{k}/scpd.xml</SCPDURL><controlURL>/{k}/control</controlURL><eventSubURL>/{k}/event</eventSubURL></service>" for k,v in SERVICES.items())
    return f'<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion><device><deviceType>{DEVICE}</deviceType><friendlyName>{escape(name)}</friendlyName><manufacturer>Local bridge</manufacturer><modelName>WiiM DLNA Bridge</modelName><UDN>{udn}</UDN><dlna:X_DLNADOC>DMR-1.50</dlna:X_DLNADOC><serviceList>{services}</serviceList></device></root>'

def scpd(service, volume_control=False):
    variables = {}
    actions = []
    for action,(ins,outs) in ACTIONS[service].items():
        if action == "SetVolume" and not volume_control: continue
        args = []
        for direction,names in (("in",ins),("out",outs)):
            for name in names.split():
                var,kind = STATE[name]
                variables[var] = kind
                args.append(f"<argument><name>{name}</name><direction>{direction}</direction><relatedStateVariable>{var}</relatedStateVariable></argument>")
        actions.append(f"<action><name>{action}</name>" + ("<argumentList>"+"".join(args)+"</argumentList>" if args else "")+"</action>")
    evented = {"SourceProtocolInfo","SinkProtocolInfo","CurrentConnectionIDs"} if service=="ConnectionManager" else {"LastChange"}
    if service!="ConnectionManager": variables["LastChange"]="string"
    def constraints(v):
        if v == "Volume":
            return "<allowedValueRange><minimum>0</minimum><maximum>100</maximum><step>1</step></allowedValueRange>"
        if v == "A_ARG_TYPE_Channel":
            return "<allowedValueList><allowedValue>Master</allowedValue></allowedValueList>"
        return ""
    states = "".join(f'<stateVariable sendEvents="{"yes" if v in evented else "no"}"><name>{v}</name><dataType>{t}</dataType>{constraints(v)}</stateVariable>' for v,t in variables.items())
    return '<?xml version="1.0"?><scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion><actionList>'+"".join(actions)+"</actionList><serviceStateTable>"+states+"</serviceStateTable></scpd>"

class SSDP(asyncio.DatagramProtocol):
    def __init__(self, ip, port, udn):
        self.ip, self.location, self.udn = ip, f"http://{ip}:{port}/description.xml", udn
        self.types = ["upnp:rootdevice", udn, DEVICE, *SERVICES.values()]
        self.transport = None
    def connection_made(self, transport):
        self.transport = transport
        self.announce()
    def usn(self, st):
        return self.udn if st == self.udn else f"{self.udn}::{st}"
    def response(self, st):
        return ("HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nEXT:\r\n"
                f"LOCATION: {self.location}\r\nSERVER: Linux/1 UPnP/1.0 WiiMBridge/0.1\r\nST: {st}\r\nUSN: {self.usn(st)}\r\n\r\n").encode()
    def datagram_received(self, data, addr):
        lines = data.decode("ascii", "ignore").splitlines()
        if not lines or lines[0].upper() != "M-SEARCH * HTTP/1.1": return
        headers = dict((k.strip().lower(),v.strip()) for line in lines[1:] if ":" in line for k,v in [line.split(":",1)])
        if headers.get("man","").lower().strip('"') != "ssdp:discover": return
        st = headers.get("st")
        for t in self.types if st == "ssdp:all" else [st] if st in self.types else []:
            self.transport.sendto(self.response(t),addr)
    def announce(self, alive=True):
        if not self.transport: return
        for t in self.types:
            msg = (f"NOTIFY * HTTP/1.1\r\nHOST: {GROUP}:1900\r\nNT: {t}\r\nNTS: ssdp:{'alive' if alive else 'byebye'}\r\nUSN: {self.usn(t)}\r\n" +
                   (f"CACHE-CONTROL: max-age=1800\r\nLOCATION: {self.location}\r\nSERVER: Linux/1 UPnP/1.0 WiiMBridge/0.1\r\n" if alive else "")+"\r\n")
            self.transport.sendto(msg.encode(),(GROUP,1900))
async def start_ssdp(ip, port, udn):
    sock = socket.socket(socket.AF_INET,socket.SOCK_DGRAM,socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        sock.bind(("",1900))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,socket.inet_aton(GROUP)+socket.inet_aton(ip))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(ip))
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,2)
        return await asyncio.get_running_loop().create_datagram_endpoint(lambda:SSDP(ip,port,udn),sock=sock)
    except BaseException:
        sock.close()
        raise
