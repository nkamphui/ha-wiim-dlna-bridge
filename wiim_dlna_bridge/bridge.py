"""Experimental WiiM DLNA receiver; no custom Home Assistant integration required."""
import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import signal
import uuid
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from aiohttp import ClientSession, ClientTimeout, web
from xml.etree import ElementTree as ET
from upnp import ACTIONS, SERVICES, SINK, descriptor, scpd, start_ssdp

LOG = logging.getLogger("wiim_bridge")
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"

@dataclass
class Config:
    host_ip: str
    wiim_ip: str
    target_entity: str
    name: str = "WiiM DLNA Bridge"
    controller_ip: str = ""
    http_port: int = 8765
    input_format: str = "auto"
    auto_play_on_uri: bool = False
    sample_rate: int = 44100
    output_mode: str = "preserve"
    volume_control: bool = False
    volume_limit: int = 60
    startup_protection: bool = True
    startup_volume: int = 15
    startup_min_volume: int = 5
    startup_wake_silence: bool = True

    def __post_init__(self):
        for addr in [self.host_ip, self.wiim_ip] + ([self.controller_ip] if self.controller_ip else []):
            ip = ipaddress.IPv4Address(addr)
            if ip.is_multicast or ip.is_unspecified or ip.is_link_local or ip.is_loopback or not ip.is_private:
                raise ValueError("Configure private LAN IPv4 addresses")
        if self.host_ip == self.wiim_ip:
            raise ValueError("WiiM and HA IP must differ")
        if not re.fullmatch(r"media_player\.[a-z0-9_]+", self.target_entity):
            raise ValueError("target_entity must be a Home Assistant media_player entity")
        if self.input_format not in {"auto","s16le","s16be","s24le","s24be"} or self.sample_rate not in {44100,48000,88200,96000,192000}:
            raise ValueError("Invalid input format/sample rate")
        if self.output_mode not in {"preserve", "mp3_192"}:
            raise ValueError("Invalid output mode")
        if type(self.volume_control) is not bool or type(self.volume_limit) is not int or not 1 <= self.volume_limit <= 100:
            raise ValueError("Invalid volume settings")
        if type(self.startup_protection) is not bool or type(self.startup_volume) is not int or not 0 <= self.startup_volume <= 100 or type(self.startup_min_volume) is not int or not 0 <= self.startup_min_volume <= 100:
            raise ValueError("Invalid startup volume settings")
        if type(self.startup_wake_silence) is not bool:
            raise ValueError("Invalid startup wake setting")
        if not 1024 <= self.http_port <= 65535:
            raise ValueError("Invalid HTTP port")

    def validate_uri(self, uri):
        try:
            u = urlsplit(uri)
            if (u.scheme != "http" or u.hostname != self.wiim_ip or u.username or
                u.password or u.fragment or (u.port is not None and not 1 <= u.port <= 65535)):
                raise ValueError
        except ValueError:
            raise UPnPError(714, "Only HTTP URLs on configured WiiM IP allowed") from None

class UPnPError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)

def xml_response(body, status=200):
    return web.Response(text='<?xml version="1.0" encoding="utf-8"?>'
        f'<s:Envelope xmlns:s="{SOAP}" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>{body}</s:Body></s:Envelope>',
        status=status, content_type="text/xml")

def soap_error(err):
    return xml_response('<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring><detail>'
        '<UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
        f'<errorCode>{err.code}</errorCode><errorDescription>{escape(err.message)}</errorDescription></UPnPError></detail></s:Fault>',500)

class IcyStripper:
    """Remove advertised ICY metadata, across arbitrary HTTP read boundaries."""
    def __init__(self, interval):
        self.interval = interval
        self.remaining = interval
        self.metadata_remaining = 0
        self.blocks = self.stripped = 0

    def feed(self, chunk):
        if not self.interval:
            return chunk
        result = bytearray()
        pos = 0
        while pos < len(chunk):
            if self.metadata_remaining:
                n = min(self.metadata_remaining, len(chunk) - pos)
                self.metadata_remaining -= n
                self.stripped += n
                pos += n
                if not self.metadata_remaining:
                    self.remaining = self.interval
            elif self.remaining:
                n = min(self.remaining, len(chunk) - pos)
                result.extend(chunk[pos:pos+n])
                self.remaining -= n
                pos += n
            else:
                self.metadata_remaining = chunk[pos] * 16
                self.blocks += 1
                self.stripped += 1
                pos += 1
                if not self.metadata_remaining:
                    self.remaining = self.interval
        return bytes(result)


def icy_interval(headers):
    raw = headers.get("icy-metaint")
    if raw is None:
        return 0
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 9 or not 1 <= int(raw) <= 100_000_000:
        raise RuntimeError("Invalid icy-metaint response header")
    return int(raw)


def live_flac_header(data):
    """Return (minimal live STREAMINFO header, end of original metadata), or None."""
    if len(data) < 4:
        return None
    if data[:4] != b"fLaC":
        raise RuntimeError("Missing FLAC marker")
    pos = 4
    info = None
    while True:
        if len(data) < pos + 4:
            return None
        kind = data[pos] & 127
        last = bool(data[pos] & 128)
        size = int.from_bytes(data[pos+1:pos+4], "big")
        end = pos+4+size
        if end > 1048576:
            raise RuntimeError("FLAC metadata too large")
        if len(data) < end:
            return None
        if pos == 4:
            if kind != 0 or size != 34:
                raise RuntimeError("Invalid FLAC STREAMINFO")
            info = bytearray(data[pos+4:end])
            # A joined live stream has unknown total samples and checksum.
            info[13] &= 0xf0
            info[14:18] = bytes(4)
            info[18:34] = bytes(16)
        if last:
            return b"fLaC\x80\x00\x00\x22" + bytes(info), end
        pos = end


def flac_crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (7 if crc & 128 else 0)) & 255
    return crc


def flac_frame_offset(data):
    """Find a structurally valid FLAC frame header with matching CRC-8."""
    pos = -1
    while True:
        pos = data.find(b"\xff", pos+1)
        if pos < 0 or pos+6 > len(data):
            return None
        a,b,c = data[pos+1:pos+4]
        if a not in (0xf8,0xf9) or not b>>4 or b&15==15 or c>>4>10 or c&1 or (c>>1)&7 in (3,7):
            continue
        first = data[pos+4]
        if first < 128:
            n=1
        else:
            n=0
            mask=128
            while first & mask:
                n+=1
                mask >>= 1
            if n<2 or n>7:
                continue
        i=pos+4+n
        if i >= len(data) or any(v&0xc0!=0x80 for v in data[pos+5:i]):
            continue
        i += {6:1,7:2}.get(b>>4,0) + {12:1,13:2,14:2}.get(b&15,0)
        if i < len(data) and flac_crc8(data[pos:i]) == data[i]:
            return pos


def mp3_frame_length(data, pos):
    if pos+4 > len(data):
        return 0
    h=int.from_bytes(data[pos:pos+4],"big")
    version=(h>>19)&3
    bitrate=(h>>12)&15
    sr=(h>>10)&3
    if h>>21!=0x7ff or version==1 or (h>>17)&3!=1 or bitrate in (0,15) or sr==3:
        return 0
    rates=(44100,48000,32000)
    rate=rates[sr]//({3:1,2:2,0:4}[version])
    table=(0,32,40,48,56,64,80,96,112,128,160,192,224,256,320) if version==3 else (0,8,16,24,32,40,48,56,64,80,96,112,128,144,160)
    return (144000 if version==3 else 72000)*table[bitrate]//rate+((h>>9)&1)


def mp3_frame_offset(data):
    pos=-1
    while True:
        pos=data.find(b"\xff",pos+1)
        if pos < 0:
            return None
        length=mp3_frame_length(data,pos)
        if length and mp3_frame_length(data,pos+length):
            return pos


class Relay:
    """One HTTP pull, one FFmpeg, bounded per-client queues for MA probing/retries."""
    def __init__(self, config, session, uri):
        self.cfg, self.session, self.uri = config, session, uri
        self.key = secrets.token_urlsafe(24)
        self.output_format = "mp3"
        self.output_mime = "audio/mpeg"
        self.output_codec = "transcode"
        self.flac_header = b""
        self.flac_pending = bytearray()
        self.clients = set()
        self.history = deque(maxlen=64)  # bounded history (up to 192 KiB)
        self.ready = asyncio.Event()
        self.done = False
        self.error = None
        self.bytes_in = self.bytes_out = self.audio_bytes = 0
        self.decoder_warnings = 0
        self.mime = ""
        self.input_demuxer = ""
        self.icy = IcyStripper(0)
        self.total_clients = 0
        self.wake_allowed = False
        self.wake_key = secrets.token_urlsafe(24)
        self.wake_fetched = asyncio.Event()
        self.wake_used = False
        self.wake_gate_checked = False
        self.wake_gate_lock = asyncio.Lock()

    @property
    def wake_url(self):
        return f"http://{self.cfg.host_ip}:{self.cfg.http_port}/wake/{self.wake_key}.mp3"

    @property
    def url(self):
        return f"http://{self.cfg.host_ip}:{self.cfg.http_port}/live/{self.key}.{self.output_format}"

    def snapshot(self):
        data = b"".join(self.history)
        offset = flac_frame_offset(data) if self.output_format == "flac" else mp3_frame_offset(data)
        if offset is None:
            return None
        return self.flac_header + data[offset:]

    async def run(self):
        proc = None
        tasks = []
        try:
            async with self.session.get(self.uri, allow_redirects=False,
                    timeout=ClientTimeout(total=None, connect=8, sock_read=15),
                    headers={"Accept-Encoding":"identity","User-Agent":"WiiM-DLNA-Bridge/0.2.0", "transferMode.dlna.org":"Streaming", "Icy-MetaData":"0"}) as source:
                if source.status != 200:
                    raise RuntimeError(f"WiiM HTTP status {source.status}")
                content_type = source.headers.get("Content-Type","")
                mime = content_type.split(";")[0].strip().lower()
                self.mime = mime
                self.icy = IcyStripper(icy_interval(source.headers))
                LOG.info("WiiM stream connected: MIME=%s; HTTP=%s.%s; Transfer-Encoding=%s; "
                         "Content-Encoding=%s; Content-Length=%s; icy-metaint=%s",
                         mime or "unknown", source.version.major, source.version.minor,
                         source.headers.get("Transfer-Encoding", "(none)")[:80],
                         source.headers.get("Content-Encoding", "(none)")[:80],
                         source.headers.get("Content-Length", "(none)")[:40],
                         self.icy.interval or "(none)")
                if self.icy.interval:
                    LOG.info("Removing ICY metadata every %d audio bytes", self.icy.interval)
                fmt = self.cfg.input_format
                rate = self.cfg.sample_rate
                channels = 2
                if fmt == "auto" and mime == "audio/l16":
                    fmt = "s16be"
                    match = re.search(r";\s*rate=(\d+)",content_type,re.I)
                    if match and 8000 <= int(match.group(1)) <= 192000: rate = int(match.group(1))
                    match = re.search(r";\s*channels=(\d+)",content_type,re.I)
                    if match and int(match.group(1)) in {1,2}: channels = int(match.group(1))
                # Treat all input as bytes; block FFmpeg network protocols and playlists.
                args = ["ffmpeg","-hide_banner","-loglevel","error","-nostdin",
                        "-protocol_whitelist","pipe","-probesize","262144","-analyzeduration","2000000"]
                if fmt != "auto":
                    args += ["-f",fmt,"-ar",str(rate),"-ac",str(channels)]
                elif mime in {"audio/mpeg", "audio/mp3", "audio/x-mp3"}:
                    args += ["-f", "mp3"]
                    fmt = "mp3"
                elif mime in {"audio/flac", "audio/x-flac"}:
                    args += ["-f", "flac"]
                    fmt = "flac"
                self.input_demuxer = fmt
                args += ["-i","pipe:0","-map","0:a:0","-vn","-map_metadata","-1"]
                if self.cfg.output_mode == "preserve" and fmt in {"mp3","flac"}:
                    self.output_format = fmt
                    self.output_mime = "audio/flac" if fmt == "flac" else "audio/mpeg"
                    self.output_codec = "copy"
                    args += ["-c:a","copy"]
                else:
                    args += ["-ac","2","-ar","44100","-c:a","libmp3lame","-b:a","192k"]
                if self.output_format == "mp3":
                    args += ["-write_xing","0","-id3v2_version","0"]
                args += ["-f",self.output_format,"-flush_packets","1","pipe:1"]
                LOG.info("FFmpeg input demuxer=%s, output=%s (%s)", fmt,self.output_format,
                         "stream copy, no re-encoding" if self.output_codec=="copy" else "MP3 192 kbps / 44100 Hz")
                proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                async def feed():
                    try:
                        async for chunk in source.content.iter_chunked(16384):
                            self.bytes_in += len(chunk)
                            audio = self.icy.feed(chunk)
                            if audio:
                                self.audio_bytes += len(audio)
                                proc.stdin.write(audio)
                                await proc.stdin.drain()
                    finally:
                        proc.stdin.close()
                async def drain():
                    while chunk := await proc.stdout.read(3072):
                        self.bytes_out += len(chunk)
                        if self.output_format == "flac" and not self.flac_header:
                            self.flac_pending.extend(chunk)
                            if len(self.flac_pending) > 1048576:
                                raise RuntimeError("FLAC metadata too large")
                            parsed = live_flac_header(self.flac_pending)
                            if parsed is None:
                                continue
                            self.flac_header, end = parsed
                            chunk = bytes(self.flac_pending[end:])
                            self.flac_pending.clear()
                            if not chunk:
                                continue
                        self.history.append(chunk)
                        if not self.ready.is_set() and self.snapshot() is not None:
                            self.ready.set()
                        for q in list(self.clients):
                            if q.full():
                                self.end_client(q)
                            else:
                                q.put_nowait(chunk)
                async def errors():
                    while line := await proc.stderr.readline():
                        self.decoder_warnings += 1
                        if self.decoder_warnings <= 12 or self.decoder_warnings % 50 == 0:
                            LOG.warning("FFmpeg [warning %d, input=%d, audio=%d]: %s",
                                        self.decoder_warnings, self.bytes_in, self.audio_bytes,
                                        line.decode(errors="replace").strip()[:300])
                tasks = [asyncio.create_task(fn()) for fn in (feed, drain, errors)]
                await asyncio.gather(*tasks)
                if await proc.wait() != 0:
                    raise RuntimeError("FFmpeg failed; try another WiiM transcoding/input format")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = type(exc).__name__ + ": " + str(exc)
            LOG.error("Relay ended with error: %s",self.error)
        finally:
            self.done = True
            self.ready.set()
            for q in list(self.clients):
                self.end_client(q)
            for task in tasks:
                task.cancel()
            if proc and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
            if tasks:
                await asyncio.gather(*tasks,return_exceptions=True)
            if proc:
                with suppress(Exception):
                    await proc.wait()
            LOG.info("Relay finished: input=%d audio=%d output=%d bytes; ICY blocks=%d, stripped=%d; FFmpeg warnings=%d; clients total=%d",
                     self.bytes_in,self.audio_bytes,self.bytes_out,self.icy.blocks,self.icy.stripped,
                     self.decoder_warnings,self.total_clients)

    def end_client(self, q):
        self.clients.discard(q)
        while not q.empty():
            q.get_nowait()
        q.put_nowait(None)

    async def serve(self, request):
        if request.method == "HEAD":
            return web.Response(headers={"Content-Type":self.output_mime,"Cache-Control":"no-store","Accept-Ranges":"none"})
        if self.done:
            raise web.HTTPGone()
        if len(self.clients) >= 8:
            raise web.HTTPServiceUnavailable()
        initial = self.snapshot()
        if initial is None:
            raise web.HTTPServiceUnavailable(headers={"Retry-After":"1"})
        q = asyncio.Queue(maxsize=256)
        q.put_nowait(initial)
        self.clients.add(q)
        self.total_clients += 1
        LOG.info("Audio client connected (active=%d, total=%d)", len(self.clients), self.total_clients)
        response = web.StreamResponse(headers={"Content-Type":self.output_mime,"Cache-Control":"no-store",
            "Accept-Ranges":"none","icy-name":"WiiM live audio"})
        try:
            await response.prepare(request)
            while (chunk := await asyncio.wait_for(q.get(), timeout=20)) is not None:
                await asyncio.wait_for(response.write(chunk), timeout=10)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            self.clients.discard(q)
            LOG.info("Audio client disconnected (active=%d)", len(self.clients))
        return response

class Bridge:
    def __init__(self, cfg, session, udn, ha_url="http://supervisor/core/api", token=""):
        self.cfg, self.session, self.udn = cfg, session, udn
        self.ha_url, self.token = ha_url.rstrip("/"), token
        self.uri, self.metadata, self.state = "", "", "NO_MEDIA_PRESENT"
        self.relay = self.relay_task = self.play_task = None
        self.error = None
        self.lock = asyncio.Lock()
        self.subs = {}
        self.volume = None
        self.volume_updated = -1e9
        self.volume_commands = 0
        self.startup_volume_status = "idle"
        self.startup_volume_actual = None
        self.startup_guard_until = 0.0
        self.startup_wake_status = "idle"

    async def ha_play_url(self, url, timeout=60):
        payload={"entity_id":self.cfg.target_entity,"media_content_type":"music",
                 "media_content_id":url,"enqueue":"replace"}
        async with self.session.post(self.ha_url+"/services/media_player/play_media",
                json=payload,headers={"Authorization":"Bearer "+self.token},
                timeout=ClientTimeout(total=timeout),allow_redirects=False) as resp:
            if not 200<=resp.status<300:
                raise RuntimeError(f"HA play_media HTTP {resp.status}")
            await resp.read()

    async def wake_target(self,relay):
        self.startup_wake_status="starting"
        relay.wake_used=True
        relay.wake_allowed=True
        LOG.info("Startup wake: requesting silent audio on %s",self.cfg.target_entity)
        try:
            await self.ha_play_url(relay.wake_url,timeout=15)
            await asyncio.wait_for(relay.wake_fetched.wait(),timeout=12)
            if relay.done or self.relay is not relay:
                raise RuntimeError("Relay stopped during silent wake")
            self.startup_wake_status="fetched"
            LOG.info("Startup wake: silent audio requested by client")
            # A GET can precede the receiver actually opening its audio session.
            await asyncio.sleep(.75)
        except BaseException:
            self.startup_wake_status="failed"
            relay.wake_allowed=False
            raise

    async def read_volume_level(self):
        """Fresh HA state; do not rely on cached requested volume for safety."""
        async with self.session.get(self.ha_url+"/states/"+self.cfg.target_entity,
                headers={"Authorization":"Bearer "+self.token},
                timeout=ClientTimeout(total=3),allow_redirects=False) as resp:
            if resp.status!=200:
                raise RuntimeError(f"Volume state HTTP {resp.status}")
            data=await resp.json()
        if data.get("state") in {"unavailable","unknown"}:
            raise RuntimeError("Target unavailable")
        level=data.get("attributes",{}).get("volume_level")
        if not isinstance(level,(int,float)) or isinstance(level,bool) or not math.isfinite(level) or not 0<=level<=1:
            raise RuntimeError("Target has no valid volume_level")
        self.volume=round(level*100)
        self.volume_updated=asyncio.get_running_loop().time()
        return level

    async def write_volume(self,value):
        payload={"entity_id":self.cfg.target_entity,"volume_level":value/100}
        async with self.session.post(self.ha_url+"/services/media_player/volume_set",
                json=payload,headers={"Authorization":"Bearer "+self.token},
                timeout=ClientTimeout(total=4),allow_redirects=False) as resp:
            if not 200<=resp.status<300:
                raise RuntimeError(f"Volume set HTTP {resp.status}")
            await resp.read()

    async def ensure_startup_volume(self,relay):
        """Clamp start volume to a configured range and verify fresh HA state."""
        self.startup_volume_actual=None
        if not self.cfg.startup_protection:
            self.startup_volume_status="disabled"
            return
        self.startup_volume_status="pending"
        ceiling=min(self.cfg.startup_volume,self.cfg.volume_limit)
        floor=min(self.cfg.startup_min_volume,ceiling)
        lower=floor/100
        limit=ceiling/100
        if floor!=self.cfg.startup_min_volume:
            LOG.warning("Startup minimum exceeds maximum; using %d%%",floor)
        def in_range(level):
            return lower-1e-8<=level<=limit+1e-8
        try:
            # No cached value: read the actual reported volume in HA.
            level=None
            try:
                level=await self.read_volume_level()
            except Exception:
                LOG.info("Startup volume: current level unavailable; attempting minimum %d%%",floor)
                if self.cfg.startup_wake_silence:
                    await self.wake_target(relay)
            if level is None or not in_range(level):
                requested=floor if level is None or level<lower else ceiling
                LOG.info("Startup volume adjustment: %s -> %d%%",
                         "unknown" if level is None else f"{level*100:.2f}%",requested)
                await self.write_volume(requested)
                # HA service acceptance is not enough: wait for a fresh state update.
                next_retry=asyncio.get_running_loop().time()+1.5
                async with asyncio.timeout(6):
                    while True:
                        try:
                            level=await self.read_volume_level()
                            # For a minimum fallback, do not accept a stale
                            # higher (but nominally in-range) state.
                            if in_range(level) and level<=requested/100+1e-8:
                                break
                        except Exception:
                            pass
                        if relay.wake_used and asyncio.get_running_loop().time()>=next_retry:
                            await self.write_volume(requested)
                            next_retry=asyncio.get_running_loop().time()+1.5
                        await asyncio.sleep(.25)
            self.startup_volume_actual=round(level*100,2)
            self.startup_volume_status="confirmed"
            if relay.wake_used:
                self.startup_wake_status="confirmed"
            LOG.info("Startup volume confirmed on %s: %.2f%% (range %d–%d%%)",
                     self.cfg.target_entity,level*100,floor,ceiling)
        except asyncio.CancelledError:
            self.startup_volume_status="cancelled"
            raise
        except Exception as exc:
            self.startup_volume_status="failed"
            if relay.wake_used:
                self.startup_wake_status="failed"
                relay.wake_allowed=False
            LOG.error("Startup volume protection refused playback: %s",type(exc).__name__)
            raise RuntimeError("Startup volume could not be confirmed; playback blocked") from None

    async def read_volume(self):
        now=asyncio.get_running_loop().time()
        if self.volume is not None and now-self.volume_updated < 1:
            return self.volume
        try:
            await self.read_volume_level()
            return self.volume
        except Exception as exc:
            LOG.warning("Cannot read target volume: %s",type(exc).__name__)
            raise UPnPError(501,"Target volume unavailable") from None

    async def set_volume(self, desired):
        if not self.cfg.volume_control:
            raise UPnPError(401,"Invalid Action")
        if not re.fullmatch(r"[0-9]{1,3}",desired) or int(desired)>100:
            raise UPnPError(402,"Invalid volume")
        if self.state!="PLAYING" or not self.relay or self.relay.done or not self.relay.clients:
            LOG.info("Volume request ignored: bridge not actively streaming")
            raise UPnPError(701,"Bridge not actively streaming")
        ceiling=self.cfg.volume_limit
        if self.cfg.startup_protection and asyncio.get_running_loop().time()<self.startup_guard_until:
            confirmed=self.startup_volume_actual
            # A WiiM restoring its previous high volume must not raise the
            # verified startup level during the initial guard interval.
            ceiling=min(ceiling,self.cfg.startup_volume,
                        math.floor(confirmed+1e-8) if confirmed is not None else self.cfg.startup_min_volume)
        value=min(int(desired),ceiling)
        try:
            await self.write_volume(value)
        except Exception as exc:
            LOG.warning("Cannot set target volume: %s",type(exc).__name__)
            raise UPnPError(501,"Target volume command failed") from None
        self.volume=value
        self.volume_updated=asyncio.get_running_loop().time()
        self.volume_commands+=1
        LOG.info("WiiM volume request %d%% -> HA %s %d%%",int(desired),self.cfg.target_entity,value)

    async def ha_play(self, relay):
        try:
            await asyncio.wait_for(relay.ready.wait(), 25)
            if relay.done or not relay.bytes_out:
                raise RuntimeError(relay.error or "No audio received")
            await self.ensure_startup_volume(relay)
            if self.relay is not relay or relay.done:
                raise RuntimeError("Relay stopped before playback")
            await self.ha_play_url(relay.url)
            relay.wake_allowed=False
            if self.relay is relay and not relay.done:
                self.state = "PLAYING"
                if self.cfg.startup_protection:
                    self.startup_guard_until=asyncio.get_running_loop().time()+5
                LOG.info("HA accepted playback on %s",self.cfg.target_entity)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.relay is relay:
                self.error = f"Playback failed: {type(exc).__name__}: {exc}"
                self.state = "STOPPED"
                LOG.error("%s",self.error)
                if self.relay_task:
                    self.relay_task.cancel()

    def relay_ended(self, relay, task):
        if self.relay is relay and not task.cancelled():
            self.state = "STOPPED"
            self.error = relay.error

    async def stop(self, new_state="STOPPED"):
        tasks = [t for t in (self.play_task,self.relay_task) if t]
        self.relay = self.play_task = self.relay_task = None
        self.state = new_state
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks,return_exceptions=True)
        # No HA media_stop: avoid stopping unrelated playback started later.

    async def play(self):
        if not self.uri:
            raise UPnPError(701,"No media URI")
        if self.relay and not self.relay.done and self.state in {"PLAYING","TRANSITIONING"}:
            return
        await self.stop()
        self.error = None
        self.startup_volume_status = "pending" if self.cfg.startup_protection else "disabled"
        self.startup_volume_actual = None
        self.startup_guard_until = 0.0
        self.startup_wake_status="idle"
        self.relay = relay = Relay(self.cfg,self.session,self.uri)
        self.state = "TRANSITIONING"
        self.relay_task = asyncio.create_task(relay.run())
        self.relay_task.add_done_callback(lambda task: self.relay_ended(relay,task))
        self.play_task = asyncio.create_task(self.ha_play(relay))

    async def action(self, service, action, a):
        if action not in ACTIONS[service]:
            raise UPnPError(401,"Invalid Action")
        if a.get("InstanceID","0") != "0":
            raise UPnPError(718,"Invalid InstanceID")
        if service == "ConnectionManager":
            if action == "GetProtocolInfo": return {"Source":"","Sink":SINK}
            if action == "GetCurrentConnectionIDs": return {"ConnectionIDs":"0"}
            if a.get("ConnectionID") != "0": raise UPnPError(706,"Invalid Connection Reference")
            return dict(RcsID=0,AVTransportID=0,ProtocolInfo="http-get:*:*:*",PeerConnectionManager="",PeerConnectionID=-1,Direction="Input",Status="OK")
        if service == "RenderingControl":
            if action == "ListPresets": return {"CurrentPresetNameList":"FactoryDefaults"}
            if a.get("Channel","Master") != "Master": raise UPnPError(402,"Invalid Args")
            if action == "SetVolume":
                await self.set_volume(a.get("DesiredVolume",""))
                return {}
            if action == "GetVolume":
                return {"CurrentVolume":await self.read_volume() if self.cfg.volume_control else 100}
            return {"CurrentMute":0}
        if action == "SetAVTransportURI":
            uri = a.get("CurrentURI","")
            if uri: self.cfg.validate_uri(uri)
            await self.stop("STOPPED" if uri else "NO_MEDIA_PRESENT")
            self.uri, self.metadata = uri, a.get("CurrentURIMetaData","")[:16384]
            self.error = None
            if uri:
                LOG.info("SetAVTransportURI accepted (WiiM host, port %s)",urlsplit(uri).port or 80)
                if self.cfg.auto_play_on_uri: await self.play()
            return {}
        if action == "Play":
            if a.get("Speed","1") != "1": raise UPnPError(717,"Unsupported play speed")
            await self.play()
            return {}
        if action == "Stop":
            await self.stop("STOPPED" if self.uri else "NO_MEDIA_PRESENT")
            return {}
        if action == "Pause":
            if self.state not in {"PLAYING","TRANSITIONING"}: raise UPnPError(701,"Not playing")
            await self.stop("PAUSED_PLAYBACK")
            return {}
        if action == "GetTransportInfo":
            return dict(CurrentTransportState=self.state,CurrentTransportStatus="ERROR_OCCURRED" if self.error else "OK",CurrentSpeed="1")
        if action == "GetPositionInfo":
            return dict(Track=int(bool(self.uri)), TrackDuration="00:00:00",TrackMetaData=self.metadata,TrackURI=self.uri,RelTime="NOT_IMPLEMENTED",AbsTime="NOT_IMPLEMENTED",RelCount=2147483647,AbsCount=2147483647)
        if action == "GetMediaInfo":
            return dict(NrTracks=int(bool(self.uri)),MediaDuration="00:00:00",CurrentURI=self.uri,CurrentURIMetaData=self.metadata,NextURI="",NextURIMetaData="",PlayMedium="NETWORK" if self.uri else "NONE",RecordMedium="NOT_IMPLEMENTED",WriteStatus="NOT_IMPLEMENTED")
        if action == "GetDeviceCapabilities":
            return dict(PlayMedia="NETWORK",RecMedia="NOT_IMPLEMENTED",RecQualityModes="NOT_IMPLEMENTED")
        if action == "GetTransportSettings":
            return dict(PlayMode="NORMAL",RecQualityMode="NOT_IMPLEMENTED")
        if action == "GetCurrentTransportActions":
            return {"Actions": "" if not self.uri else "Stop,Pause" if self.state in {"PLAYING","TRANSITIONING"} else "Play,Stop"}

    def trusted(self, request):
        return request.remote in {self.cfg.wiim_ip,self.cfg.controller_ip,self.cfg.host_ip}

    async def control(self, request):
        if not self.trusted(request):
            raise web.HTTPForbidden()
        service = request.match_info["service"]
        if service not in SERVICES:
            raise web.HTTPNotFound()
        try:
            raw = await request.read()
            xml = raw.decode("utf-8")
            if "<!" in xml or "\x00" in xml:
                raise UPnPError(402,"XML declarations other than UTF-8 prolog not supported")
            root = ET.fromstring(xml)
            body = root.find(f"{{{SOAP}}}Body")
            if body is None or len(body)!=1: raise UPnPError(402,"Invalid Args")
            cmd = body[0]
            prefix = "{"+SERVICES[service]+"}"
            if not cmd.tag.startswith(prefix): raise UPnPError(401,"Invalid Action")
            action = cmd.tag[len(prefix):]
            header = request.headers.get("SOAPAction","").strip('"')
            if header != SERVICES[service]+"#"+action: raise UPnPError(401,"Invalid Action")
            args = {x.tag.split("}")[-1]:x.text or "" for x in cmd}
            if action in ACTIONS[service] and any(k not in args for k in ACTIONS[service][action][0].split()):
                raise UPnPError(402,"Missing Args")
            LOG.info("SOAP %s.%s from %s",service,action,request.remote)
            async with self.lock:
                result = await self.action(service,action,args)
            fields = "".join(f"<{k}>{escape(str(v))}</{k}>" for k,v in result.items())
            return xml_response(f'<u:{action}Response xmlns:u="{SERVICES[service]}">{fields}</u:{action}Response>')
        except UPnPError as exc:
            return soap_error(exc)
        except Exception:
            LOG.exception("Invalid SOAP request")
            return soap_error(UPnPError(402,"Invalid Args"))

    async def desc(self, request):
        return web.Response(text=descriptor(self.cfg.name,self.udn),content_type="text/xml")
    async def scpd(self, request):
        service=request.match_info["service"]
        if service not in SERVICES: raise web.HTTPNotFound()
        return web.Response(text=scpd(service,self.cfg.volume_control),content_type="text/xml")
    async def event(self, request):
        # GENA callback destinations must be the same trusted LAN host that subscribes.
        if not self.trusted(request): raise web.HTTPForbidden()
        service = request.match_info["service"]
        if service not in SERVICES: raise web.HTTPNotFound()
        now = asyncio.get_running_loop().time()
        self.subs = {k:v for k,v in self.subs.items() if v["expires"] > now}
        sid = request.headers.get("SID")
        if request.method == "UNSUBSCRIBE":
            if sid not in self.subs or self.subs[sid]["service"] != service or self.subs[sid]["peer"] != request.remote:
                return web.Response(status=412)
            del self.subs[sid]
            return web.Response()
        timeout = request.headers.get("TIMEOUT","Second-1800")
        duration = min(1800,max(30,int(timeout[7:]))) if timeout.startswith("Second-") and timeout[7:].isdigit() and len(timeout) < 20 else 1800
        if sid:
            if sid not in self.subs or self.subs[sid]["service"] != service or self.subs[sid]["peer"] != request.remote:
                return web.Response(status=412)
            self.subs[sid]["expires"] = now+duration
        else:
            callback = request.headers.get("CALLBACK","")
            if request.headers.get("NT") != "upnp:event" or len(self.subs)>=16 or not re.fullmatch(r"<[^<>]+>",callback):
                return web.Response(status=412)
            url = callback[1:-1]
            try:
                u=urlsplit(url)
                if u.scheme!="http" or u.hostname!=request.remote or u.username or u.password or u.fragment or (u.port is not None and not 1<=u.port<=65535): raise ValueError
            except ValueError:
                return web.Response(status=412)
            sid="uuid:"+str(uuid.uuid4())
            self.subs[sid] = dict(service=service,peer=request.remote,url=url,expires=now+duration,seq=0,last=None)
        return web.Response(headers={"SID":sid,"TIMEOUT":f"Second-{duration}"})

    def event_values(self, service):
        if service=="ConnectionManager":
            return {"SourceProtocolInfo":"","SinkProtocolInfo":SINK,"CurrentConnectionIDs":"0"}
        if service=="RenderingControl":
            level=self.volume if self.cfg.volume_control else 100
            volume=f'<Volume channel="Master" val="{level}"/>' if level is not None else ""
            return {"LastChange":'<Event xmlns="urn:schemas-upnp-org:metadata-1-0/RCS/"><InstanceID val="0">'+volume+'<Mute channel="Master" val="0"/></InstanceID></Event>'}
        from xml.sax.saxutils import quoteattr
        fields = {"TransportState":self.state,"TransportStatus":"ERROR_OCCURRED" if self.error else "OK","TransportPlaySpeed":"1","AVTransportURI":self.uri,"CurrentTrackURI":self.uri}
        return {"LastChange":'<Event xmlns="urn:schemas-upnp-org:metadata-1-0/AVT/"><InstanceID val="0">'+ "".join(f"<{k} val={quoteattr(v)}/>" for k,v in fields.items())+"</InstanceID></Event>"}

    async def event_loop(self):
        async def notify(sid, sub, values):
            body = '<?xml version="1.0"?><e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'+ "".join(f"<e:property><{k}>{escape(v)}</{k}></e:property>" for k,v in values.items())+"</e:propertyset>"
            try:
                async with self.session.request("NOTIFY",sub["url"],data=body.encode(),headers={"Content-Type":"text/xml; charset=utf-8","NT":"upnp:event","NTS":"upnp:propchange","SID":sid,"SEQ":str(sub["seq"])},timeout=ClientTimeout(total=3),allow_redirects=False) as resp:
                    if resp.status >= 300: raise RuntimeError("Callback rejected")
                sub["seq"] = (sub["seq"]+1) % 4294967296 or 1
                sub["last"] = values
            except Exception:
                self.subs.pop(sid,None)
                LOG.info("GENA callback unavailable; subscription removed")
        while True:
            now = asyncio.get_running_loop().time()
            pending=[]
            for sid,sub in list(self.subs.items()):
                if sub["expires"] <= now:
                    self.subs.pop(sid,None)
                    continue
                values = self.event_values(sub["service"])
                if values != sub["last"]: pending.append(notify(sid,sub,values))
            if pending: await asyncio.gather(*pending)
            await asyncio.sleep(.5)

    async def lifecycle(self, app):
        task = asyncio.create_task(self.event_loop())
        yield
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    async def stream(self, request):
        relay=self.relay
        if not relay or request.match_info["key"]!=relay.key or request.match_info["ext"]!=relay.output_format: raise web.HTTPNotFound()
        # On the silent wake path verify fresh volume again at the actual
        # media request, before releasing any non-silent audio.
        if request.method=="GET" and relay.wake_used:
            async with relay.wake_gate_lock:
                if not relay.wake_gate_checked:
                    try:
                        if self.startup_volume_status!="confirmed" or self.startup_volume_actual is None:
                            raise RuntimeError("Startup volume not confirmed")
                        ceiling=min(self.cfg.startup_volume,self.cfg.volume_limit,self.startup_volume_actual)/100
                        async with asyncio.timeout(5):
                            while True:
                                try:
                                    level=await self.read_volume_level()
                                    if level<=ceiling+1e-8:
                                        break
                                except Exception:
                                    pass
                                await asyncio.sleep(.25)
                        if relay.done or self.relay is not relay:
                            raise RuntimeError("Relay stopped")
                        relay.wake_gate_checked=True
                        self.startup_wake_status="released"
                        LOG.info("Startup wake: real audio released at %.2f%%",level*100)
                    except Exception:
                        self.startup_wake_status="failed"
                        self.startup_volume_status="failed"
                        self.error="Startup volume changed or unavailable before actual audio"
                        self.state="STOPPED"
                        relay.wake_allowed=False
                        if self.relay_task:
                            self.relay_task.cancel()
                        if self.play_task:
                            self.play_task.cancel()
                        LOG.error("Startup wake: real audio blocked; volume no longer confirmed")
                        raise web.HTTPServiceUnavailable()
        return await relay.serve(request)

    async def wake_stream(self,request):
        relay=self.relay
        if not relay or not relay.wake_allowed or request.match_info["key"]!=relay.wake_key:
            raise web.HTTPNotFound()
        if request.method=="GET":
            relay.wake_fetched.set()
        return web.FileResponse(Path(__file__).with_name("wake_silence.mp3"),
                headers={"Content-Type":"audio/mpeg","Cache-Control":"no-store"})

    async def status(self, request):
        # No URI, token or audio key exposed.
        r=self.relay
        return web.json_response({"state":self.state,"target":self.cfg.target_entity,
            "uri_set":bool(self.uri),"error":bool(self.error),"input_bytes":r.bytes_in if r else 0,
            "output_bytes":r.bytes_out if r else 0,"clients":len(r.clients) if r else 0,
            "version":"0.2.0","startup_wake_silence":self.cfg.startup_wake_silence,"startup_wake_status":self.startup_wake_status,"startup_min_volume":self.cfg.startup_min_volume,"startup_protection":self.cfg.startup_protection,"startup_volume":self.cfg.startup_volume,"startup_volume_status":self.startup_volume_status,"startup_volume_actual":self.startup_volume_actual,"startup_guard_active":bool(self.state=="PLAYING" and self.cfg.startup_protection and asyncio.get_running_loop().time()<self.startup_guard_until),"volume_control":self.cfg.volume_control,"volume_limit":self.cfg.volume_limit,"target_volume":self.volume,"volume_commands":self.volume_commands,"output_mode":self.cfg.output_mode,"output_format":r.output_format if r else "", "output_codec":r.output_codec if r else "","mime":r.mime if r else "", "input_demuxer":r.input_demuxer if r else "",
            "audio_bytes":r.audio_bytes if r else 0, "icy_metaint":r.icy.interval if r else 0,
            "icy_blocks":r.icy.blocks if r else 0, "icy_stripped_bytes":r.icy.stripped if r else 0,
            "decoder_warnings":r.decoder_warnings if r else 0,"clients_total":r.total_clients if r else 0})
    def app(self):
        app=web.Application(client_max_size=65536)
        app.cleanup_ctx.append(self.lifecycle)
        app.router.add_get("/description.xml", self.desc)
        app.router.add_get("/{service}/scpd.xml", self.scpd)
        app.router.add_post("/{service}/control", self.control)
        app.router.add_route("SUBSCRIBE","/{service}/event", self.event)
        app.router.add_route("UNSUBSCRIBE","/{service}/event", self.event)
        app.router.add_get("/live/{key}.{ext:mp3|flac}", self.stream)
        app.router.add_get("/wake/{key}.mp3",self.wake_stream)
        app.router.add_get("/status", self.status)
        return app

async def main():
    cfg=Config(**json.loads(Path("/data/options.json").read_text()))
    token=os.environ.get("SUPERVISOR_TOKEN")
    if not token: raise RuntimeError("Missing SUPERVISOR_TOKEN")
    path=Path("/data/renderer-id")
    if not path.exists(): path.write_text(str(uuid.uuid4()))
    udn="uuid:"+str(uuid.UUID(path.read_text().strip()))
    async with ClientSession(trust_env=False) as session:
        bridge=Bridge(cfg,session,udn,token=token)
        runner=web.AppRunner(bridge.app(),access_log=None,shutdown_timeout=3)
        await runner.setup()
        sock=protocol=None
        try:
            await web.TCPSite(runner,cfg.host_ip,cfg.http_port).start()
            sock,protocol=await start_ssdp(cfg.host_ip,cfg.http_port,udn)
            LOG.info("Renderer '%s' available at http://%s:%s/status, target=%s",cfg.name,cfg.host_ip,cfg.http_port,cfg.target_entity)
            done=asyncio.Event()
            loop=asyncio.get_running_loop()
            for sig in (signal.SIGTERM,signal.SIGINT):
                loop.add_signal_handler(sig,done.set)
            while not done.is_set():
                try: await asyncio.wait_for(done.wait(),timeout=600)
                except asyncio.TimeoutError: protocol.announce()
        finally:
            if protocol: protocol.announce(False)
            if sock: sock.close()
            await bridge.stop()
            await runner.cleanup()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
