import asyncio
import json
import sys
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from aiohttp import web, ClientSession
from aiohttp.test_utils import TestServer
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"wiim_dlna_bridge"))
from bridge import Config, Bridge, Relay, IcyStripper, icy_interval, UPnPError, SOAP
from upnp import SERVICES, DEVICE, SSDP, descriptor, scpd

class UnitTests(unittest.TestCase):
    def test_icy_split_boundaries(self):
        source = b"abc" + bytes([1]) + b"x"*16 + b"def" + bytes([0]) + b"ghi"
        for size in range(1, len(source)+1):
            stripper = IcyStripper(3)
            result = b"".join(stripper.feed(source[i:i+size]) for i in range(0,len(source),size))
            self.assertEqual(result, b"abcdefghi")
            self.assertEqual(stripper.blocks,2)
            self.assertEqual(stripper.stripped,18)
        self.assertEqual(IcyStripper(0).feed(source), source)
        for value in ("0","-1","bad","999999999999"):
            with self.assertRaises(RuntimeError): icy_interval({"icy-metaint":value})

    def test_validate_uri(self):
        c=Config("192.168.1.10","192.168.1.20","media_player.google_group")
        c.validate_uri("http://192.168.1.20:1234/audio")
        for uri in ["http://192.168.1.21/audio","http://localhost/audio","file:///etc/passwd","http://192.168.1.20@192.168.1.21", "http://user@192.168.1.20","http://192.168.1.20:99999","https://192.168.1.20"]:
            with self.subTest(uri=uri), self.assertRaises(UPnPError): c.validate_uri(uri)
    def test_xml_and_ssdp(self):
        ET.fromstring(descriptor("CD & Google","uuid:test"))
        for service in SERVICES: ET.fromstring(scpd(service))
        p=SSDP("192.168.1.10",8765,"uuid:test")
        assert b"ST: "+DEVICE.encode() in p.response(DEVICE)
        assert b"LOCATION: http://192.168.1.10:8765/description.xml" in p.response(DEVICE)
        class Fake:
            def __init__(self): self.sent=[]
            def sendto(self, data,addr): self.sent.append((data,addr))
        p.transport=Fake()
        p.datagram_received(b'M-SEARCH * HTTP/1.1\r\nMAN: "ssdp:discover"\r\nST: ssdp:all\r\n\r\n',("192.168.1.20",1234))
        self.assertEqual(len(p.transport.sent),6)
        p.datagram_received(b'M-SEARCH * HTTP/1.1\r\nMAN: "ssdp:discover"\r\nST: unrelated\r\n\r\n',("192.168.1.20",1234))
        self.assertEqual(len(p.transport.sent),6)

class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session=ClientSession()
        self.requests=[]
        self.pulls=0
        self.audio=b""
        self.proc=None
        self.blocked=False
        self.events=[]
        self.target_volume=.22
        self.volume_requests=[]
        self.volume_failed=False
        self.volume_unchanged=False
        self.volume_unknown=False
        self.stale_volume_reads=0
        self.volume_at_play=[]
        self.wake_requests=[]
        self.wake_started=False
        self.wake_required=False
        self.wake_failed=False
        self.wake_ignore_first_volume=False
        self.raise_volume_on_real_play=False
        self.real_rejected=asyncio.Event()
        async def upstream(request):
            self.pulls+=1
            if self.blocked: raise web.HTTPFound("http://127.0.0.2/invalid")
            # Silent PCM is synthetic test data, not a recording.
            response=web.StreamResponse(headers={"Content-Type":"audio/L16"})
            await response.prepare(request)
            try:
                while True:
                    await response.write(bytes(17640))
                    await asyncio.sleep(.1)
            except (ConnectionError,asyncio.CancelledError):
                return response
        async def ha(request):
            data=await request.json()
            if "/wake/" in data["media_content_id"]:
                self.wake_requests.append(data)
                if self.wake_failed:
                    return web.Response(status=500)
                async with self.session.head(data["media_content_id"]) as r:
                    self.assertEqual(r.status,200)
                    self.assertEqual(r.headers["Content-Type"],"audio/mpeg")
                    self.assertFalse(self.bridge.relay.wake_fetched.is_set())
                async with self.session.get(data["media_content_id"]) as r:
                    self.assertEqual(r.status,200)
                    self.assertGreater(len(await r.read()),1000)
                self.wake_started=True
                return web.json_response([])
            self.volume_at_play.append(self.target_volume)
            self.requests.append((request.headers.get("Authorization"),data))
            if self.raise_volume_on_real_play:
                self.target_volume=.4
                async with self.session.get(data["media_content_id"]) as r:
                    self.assertEqual(r.status,503)
                    self.real_rejected.set()
                return web.json_response([])
            async with self.session.head(data["media_content_id"]) as r:
                assert r.status==200 and r.headers["Content-Type"]=="audio/mpeg"
            # Simulate MA probe + playback with two independent GETs.
            async def consumer():
                async with self.session.get(data["media_content_id"]) as r:
                    assert r.status==200
                    return await asyncio.wait_for(r.content.readexactly(8192),8)
            one,two=await asyncio.gather(consumer(),consumer())
            self.audio=one+two
            return web.json_response([])
        mock=web.Application()
        async def callback(request):
            self.events.append((dict(request.headers),await request.text()))
            return web.Response()
        mock.router.add_route("NOTIFY","/callback",callback)
        async def target_state(request):
            self.assertEqual(request.headers.get("Authorization"),"Bearer test-token")
            if self.volume_unknown:
                return web.json_response({"state":"playing","attributes":{}})
            if self.stale_volume_reads:
                self.stale_volume_reads-=1
                return web.json_response({"state":"playing","attributes":{"volume_level":.15}})
            return web.json_response({"state":"playing","attributes":{"volume_level":self.target_volume}})
        async def target_volume(request):
            self.assertEqual(request.headers.get("Authorization"),"Bearer test-token")
            data=await request.json()
            if self.volume_failed:
                return web.Response(status=500)
            self.volume_requests.append(data)
            if self.wake_ignore_first_volume and len(self.volume_requests)==1:
                return web.json_response([])
            if not self.volume_unchanged and (not self.wake_required or self.wake_started):
                self.target_volume=data["volume_level"]
                self.volume_unknown=False
            return web.json_response([])
        mock.router.add_get("/api/states/media_player.google_group",target_state)
        mock.router.add_post("/api/services/media_player/volume_set",target_volume)
        mock.router.add_get("/source",upstream)
        mock.router.add_post("/api/services/media_player/play_media",ha)
        self.mock=TestServer(mock)
        await self.mock.start_server()
        self.cfg=Config("192.168.1.10","192.168.1.20","media_player.google_group")
        # Only tests use a loopback source; runtime config rejects it.
        self.cfg.wiim_ip="127.0.0.1"
        self.cfg.host_ip="127.0.0.1"
        self.bridge=Bridge(self.cfg,self.session,"uuid:test",str(self.mock.make_url("/api")),"test-token")
        self.server=TestServer(self.bridge.app())
        await self.server.start_server()
        self.cfg.http_port=self.server.port
    async def asyncTearDown(self):
        await self.bridge.stop()
        await self.session.close()
        await self.server.close()
        await self.mock.close()
    async def soap(self,action,params=None,service="AVTransport"):
        params=params or {}
        fields="".join(f"<{k}>{escape(str(v))}</{k}>" for k,v in params.items())
        body=f'<s:Envelope xmlns:s="{SOAP}"><s:Body><u:{action} xmlns:u="{SERVICES[service]}">{fields}</u:{action}></s:Body></s:Envelope>'
        async with self.session.post(self.server.make_url(f"/{service}/control"),data=body,headers={"SOAPAction":f'"{SERVICES[service]}#{action}"'}) as resp:
            return resp.status,await resp.text()
    async def set_uri(self):
        return await self.soap("SetAVTransportURI",{"InstanceID":0,"CurrentURI":str(self.mock.make_url("/source")),"CurrentURIMetaData":""})
    async def wait_state(self,state):
        async with asyncio.timeout(15):
            while self.bridge.state!=state:
                await asyncio.sleep(.05)
    async def test_full_path(self):
        status,_=await self.set_uri()
        self.assertEqual(status,200)
        self.assertEqual(self.bridge.state,"STOPPED")
        self.assertEqual((await self.soap("Play",{"InstanceID":0,"Speed":1}))[0],200)
        await self.wait_state("PLAYING")
        self.assertEqual(self.pulls,1)
        self.assertEqual(self.volume_at_play,[.15])
        self.assertEqual(self.bridge.startup_volume_status,"confirmed")
        self.assertEqual(self.bridge.startup_volume_actual,15)
        self.assertEqual(len(self.requests),1)
        self.assertEqual(self.requests[0][0],"Bearer test-token")
        self.assertEqual(self.requests[0][1]["entity_id"],"media_player.google_group")
        self.assertGreaterEqual(len(self.audio),16384)
        # Decode real relayed MP3 to prove it is audio, not only HTTP bytes.
        proc=await asyncio.create_subprocess_exec("ffmpeg","-v","error","-f","mp3","-i","pipe:0","-f","null","-",stdin=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        _,err=await proc.communicate(self.audio[:8192])
        self.assertEqual(proc.returncode,0,err.decode())
        old=self.bridge.relay.url
        self.assertEqual((await self.soap("Pause",{"InstanceID":0}))[0],200)
        self.assertEqual(self.bridge.state,"PAUSED_PLAYBACK")
        async with self.session.get(old) as r: self.assertEqual(r.status,404)
        self.assertEqual((await self.soap("Play",{"InstanceID":0,"Speed":1}))[0],200)
        await self.wait_state("PLAYING")
        self.assertEqual(self.pulls,2)
        self.assertEqual((await self.soap("Stop",{"InstanceID":0}))[0],200)
        self.assertEqual(self.bridge.state,"STOPPED")
        self.assertIsNone(self.bridge.relay)
    async def test_bad_uri_and_redirect(self):
        status,body=await self.soap("SetAVTransportURI",{"InstanceID":0,"CurrentURI":"http://192.168.1.200/a","CurrentURIMetaData":""})
        self.assertEqual(status,500)
        self.assertIn("<errorCode>714",body)
        self.blocked=True
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("STOPPED")
        self.assertFalse(self.requests)
        self.assertTrue(self.bridge.error)
    async def test_gena(self):
        event_url=self.server.make_url("/AVTransport/event")
        headers={"NT":"upnp:event","CALLBACK":"<"+str(self.mock.make_url("/callback"))+">","TIMEOUT":"Second-120"}
        async with self.session.request("SUBSCRIBE",event_url,headers=headers) as r:
            self.assertEqual(r.status,200)
            sid=r.headers["SID"]
        async with asyncio.timeout(3):
            while not self.events: await asyncio.sleep(.05)
        self.assertIn("NO_MEDIA_PRESENT",self.events[0][1])
        self.assertEqual(self.events[0][0]["SEQ"],"0")
        await self.set_uri()
        async with asyncio.timeout(3):
            while len(self.events)<2: await asyncio.sleep(.05)
        self.assertIn("STOPPED",self.events[1][1])
        async with self.session.request("UNSUBSCRIBE",event_url,headers={"SID":sid}) as r:
            self.assertEqual(r.status,200)
        headers["CALLBACK"]="<http://192.168.1.40/callback>"
        async with self.session.request("SUBSCRIBE",event_url,headers=headers) as r:
            self.assertEqual(r.status,412)
    async def test_startup_volume_ceiling_and_guard(self):
        self.target_volume=1.0
        self.bridge.volume=6
        self.bridge.volume_updated=asyncio.get_running_loop().time()
        self.cfg.volume_limit=20
        self.cfg.startup_volume=15
        await self.set_uri()
        self.assertEqual((await self.soap("Play",{"InstanceID":0,"Speed":1}))[0],200)
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.15])
        self.assertEqual(self.volume_requests[0]["volume_level"],.15)
        self.cfg.volume_control=True
        self.bridge.relay.clients.add(asyncio.Queue())
        params={"InstanceID":0,"Channel":"Master","DesiredVolume":100}
        self.assertEqual((await self.soap("SetVolume",params,"RenderingControl"))[0],200)
        self.assertEqual(self.volume_requests[-1]["volume_level"],.15)
        self.bridge.startup_guard_until=0
        self.assertEqual((await self.soap("SetVolume",params,"RenderingControl"))[0],200)
        self.assertEqual(self.volume_requests[-1]["volume_level"],.20)

    async def test_startup_does_not_raise_existing_volume(self):
        self.target_volume=.06
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.06])
        self.assertEqual(self.volume_requests,[])
        self.assertEqual(self.bridge.startup_volume_actual,6)
        self.cfg.volume_control=True
        self.bridge.relay.clients.add(asyncio.Queue())
        params={"InstanceID":0,"Channel":"Master","DesiredVolume":100}
        self.assertEqual((await self.soap("SetVolume",params,"RenderingControl"))[0],200)
        self.assertEqual(self.volume_requests[-1]["volume_level"],.06)
        self.assertEqual((await self.soap("SetVolume",dict(params,DesiredVolume=0),"RenderingControl"))[0],200)
        self.assertEqual(self.volume_requests[-1]["volume_level"],0)

    async def test_startup_raises_below_minimum(self):
        self.target_volume=.02
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.05])
        self.assertEqual(self.volume_requests[0]["volume_level"],.05)
        self.assertEqual(self.bridge.startup_volume_actual,5)

    async def test_startup_unknown_uses_minimum(self):
        self.target_volume=.8
        self.volume_unknown=True
        self.wake_required=True
        self.wake_ignore_first_volume=True
        self.stale_volume_reads=1
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.05])
        self.assertEqual(self.volume_requests[0]["volume_level"],.05)
        self.assertEqual(self.bridge.startup_volume_actual,5)
        self.assertEqual(self.stale_volume_reads,0)
        self.assertEqual(len(self.wake_requests),1)
        self.assertGreaterEqual(len(self.volume_requests),2)
        self.assertTrue(self.wake_started)
        self.assertEqual(self.bridge.startup_wake_status,"released")

    async def test_startup_wake_failure_blocks_real_audio(self):
        self.target_volume=.8
        self.volume_unknown=True
        self.wake_failed=True
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("STOPPED")
        self.assertEqual(len(self.wake_requests),1)
        self.assertEqual(self.requests,[])
        self.assertEqual(self.bridge.startup_wake_status,"failed")

    async def test_startup_wake_rechecks_on_real_media_request(self):
        self.target_volume=.8
        self.volume_unknown=True
        self.wake_required=True
        self.raise_volume_on_real_play=True
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("STOPPED")
        self.assertEqual(self.bridge.startup_wake_status,"failed")
        self.assertEqual(len(self.wake_requests),1)
        self.assertEqual(self.audio,b"")
        self.assertEqual(self.bridge.relay.total_clients,0)
        self.assertTrue(self.bridge.error)

    async def test_startup_minimum_never_exceeds_ceiling(self):
        self.cfg.startup_min_volume=20
        self.cfg.startup_volume=15
        self.cfg.volume_limit=10
        self.target_volume=.02
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.10])
        self.assertEqual(self.volume_requests[0]["volume_level"],.10)

    async def test_startup_refuses_failed_volume_set(self):
        self.target_volume=.8
        self.volume_failed=True
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("STOPPED")
        self.assertEqual(self.requests,[])
        self.assertEqual(self.bridge.startup_volume_status,"failed")
        self.assertTrue(self.bridge.error)

    async def test_startup_refuses_unconfirmed_volume_set(self):
        self.target_volume=.8
        self.volume_unchanged=True
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("STOPPED")
        self.assertEqual(self.requests,[])
        self.assertEqual(self.volume_requests[0]["volume_level"],.15)
        self.assertEqual(self.bridge.startup_volume_status,"failed")

    async def test_disabled_startup_protection(self):
        self.target_volume=.2
        self.cfg.startup_protection=False
        await self.set_uri()
        await self.soap("Play",{"InstanceID":0,"Speed":1})
        await self.wait_state("PLAYING")
        self.assertEqual(self.volume_at_play,[.2])
        self.assertEqual(self.volume_requests,[])
        self.assertEqual(self.bridge.startup_volume_status,"disabled")

    async def test_volume_control(self):
        params={"InstanceID":0,"Channel":"Master","DesiredVolume":40}
        rc="RenderingControl"
        self.assertNotIn("SetVolume",scpd(rc))
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],500)
        self.cfg.volume_control=True
        self.assertIn("SetVolume",scpd(rc,True))
        async with self.session.get(self.server.make_url("/RenderingControl/scpd.xml")) as reply:
            self.assertIn("SetVolume",await reply.text())
        status,body=await self.soap("GetVolume",{"InstanceID":0,"Channel":"Master"},rc)
        self.assertEqual(status,200)
        self.assertIn("<CurrentVolume>22</CurrentVolume>",body)
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],500)
        self.assertFalse(self.volume_requests)
        relay=Relay(self.cfg,self.session,str(self.mock.make_url("/source")))
        self.bridge.relay=relay
        self.bridge.state="PLAYING"
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],500)
        relay.clients.add(asyncio.Queue())
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],200)
        self.assertEqual(self.volume_requests[-1],{"entity_id":"media_player.google_group","volume_level":.4})
        self.assertEqual(self.bridge.volume,40)
        self.assertIn('val="40"',self.bridge.event_values(rc)["LastChange"])
        for bad in ["101","-2","nan","foo",""]:
            self.assertEqual((await self.soap("SetVolume",dict(params,DesiredVolume=bad),rc))[0],500)
        self.assertEqual((await self.soap("SetVolume",dict(params,Channel="LF"),rc))[0],500)
        self.assertEqual(len(self.volume_requests),1)
        self.assertEqual((await self.soap("SetVolume",dict(params,DesiredVolume=100),rc))[0],200)
        self.assertEqual(self.volume_requests[-1]["volume_level"],.60)
        self.assertEqual(self.bridge.volume_commands,2)
        self.volume_failed=True
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],500)
        self.assertEqual(self.bridge.volume_commands,2)
        self.cfg.host_ip="192.168.1.3"
        self.cfg.wiim_ip="192.168.1.2"
        self.assertEqual((await self.soap("SetVolume",params,rc))[0],403)
        self.assertEqual(len(self.volume_requests),2)

    async def test_untrusted_control(self):
        self.cfg.wiim_ip="192.168.1.2"
        self.cfg.host_ip="192.168.1.3"
        self.assertEqual((await self.soap("Play",{"InstanceID":0,"Speed":1}))[0],403)

class CodecTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_codecs_with_chunking_and_icy_metadata(self):
        """Generate synthetic noise, not music, and insert periodic ICY blocks."""
        for mime, demuxer, args, interval in [
            ("audio/mpeg","mp3",["-c:a","libmp3lame","-b:a","128k","-f","mp3"],16000),
            ("audio/mpeg","mp3",["-c:a","libmp3lame","-b:a","320k","-f","mp3"],0),
            ("audio/x-flac","flac",["-c:a","flac","-sample_fmt","s32","-bits_per_raw_sample","24","-f","flac"],16000),
        ]:
            with self.subTest(mime=mime, args=args):
                proc=await asyncio.create_subprocess_exec(
                    "ffmpeg","-v","error","-f","lavfi","-i","anoisesrc=seed=42:sample_rate=48000",
                    "-t","3","-ac","2",*args,"pipe:1",stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
                audio,err=await proc.communicate()
                self.assertEqual(proc.returncode,0,err.decode())
                payload=bytearray()
                if interval:
                    for offset in range(0,len(audio),interval):
                        fragment=audio[offset:offset+interval]
                        payload.extend(fragment)
                        if len(fragment)==interval:
                            if offset==0:
                                payload.extend(bytes([1])+b"test".ljust(16,b"\0"))
                            else:
                                payload.extend(bytes([0]))
                else:
                    payload.extend(audio)

                async def source(request):
                    self.assertEqual(request.headers.get("Icy-MetaData"),"0")
                    headers={"Content-Type":mime}
                    if interval: headers["icy-metaint"]=str(interval)
                    response=web.StreamResponse(headers=headers)
                    await response.prepare(request)
                    for i in range(0,len(payload),997):
                        await response.write(payload[i:i+997])
                    await response.write_eof()
                    return response

                app=web.Application()
                app.router.add_get("/source",source)
                async with TestServer(app) as server, ClientSession() as session:
                    cfg=Config("192.168.1.10","192.168.1.20","media_player.google_group")
                    relay=Relay(cfg,session,str(server.make_url("/source")))
                    await asyncio.wait_for(relay.run(),15)
                    self.assertIsNone(relay.error)
                    self.assertEqual(relay.input_demuxer,demuxer)
                    self.assertEqual(relay.bytes_in,len(payload))
                    self.assertEqual(relay.audio_bytes,len(audio))
                    self.assertEqual(relay.icy.stripped,len(payload)-len(audio))
                    self.assertEqual(relay.decoder_warnings,0)
                    self.assertEqual(relay.output_format,demuxer)
                    self.assertEqual(relay.output_codec,"copy")
                    self.assertGreater(relay.bytes_out,40000)
                    snap = relay.snapshot()
                    self.assertIsNotNone(snap)
                    if demuxer == "flac":
                        self.assertTrue(snap.startswith(b"fLaC"))
                        self.assertEqual(snap[4],128)
                        self.assertEqual(snap[5:8],b"\x00\x00\x22")
                        packed=int.from_bytes(snap[18:26],"big")
                        self.assertEqual(packed>>44,48000)
                        self.assertEqual(((packed>>36)&31)+1,24)
                        self.assertEqual(packed&((1<<36)-1),0)
                    dec=await asyncio.create_subprocess_exec("ffmpeg","-v","error","-f",demuxer,
                        "-i","pipe:0","-f","null","-",stdin=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
                    _,errors=await dec.communicate(snap)
                    self.assertEqual(dec.returncode,0,errors.decode())
                    self.assertEqual(errors,b"")
                    async def hashes(data):
                        probe=await asyncio.create_subprocess_exec("ffprobe","-v","error","-f",demuxer,
                            "-show_packets","-show_data_hash","sha256","-show_entries","packet=data_hash",
                            "-of","json","pipe:0",stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE)
                        result,err=await probe.communicate(data)
                        self.assertEqual(probe.returncode,0,err.decode())
                        return [x["data_hash"] for x in json.loads(result)["packets"]]
                    original=await hashes(audio)
                    copied=await hashes(snap)
                    self.assertGreater(len(copied),1)
                    self.assertEqual(copied,original[-len(copied):])
                    cfg.output_mode="mp3_192"
                    fallback=Relay(cfg,session,str(server.make_url("/source")))
                    await asyncio.wait_for(fallback.run(),15)
                    self.assertIsNone(fallback.error)
                    self.assertEqual(fallback.output_format,"mp3")
                    self.assertEqual(fallback.output_codec,"transcode")
                    self.assertGreater(fallback.bytes_out,60000)
                    self.assertEqual(fallback.decoder_warnings,0)

    async def test_flac_live_http_multiple_clients(self):
        proc=await asyncio.create_subprocess_exec("ffmpeg","-v","error","-f","lavfi","-i",
            "anoisesrc=seed=42:sample_rate=48000","-t","6","-ac","2","-c:a","flac","-sample_fmt","s32",
            "-bits_per_raw_sample","24","-f","flac","pipe:1",stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        audio,err=await proc.communicate()
        self.assertEqual(proc.returncode,0,err.decode())
        stop=asyncio.Event()
        async def upstream(request):
            response=web.StreamResponse(headers={"Content-Type":"audio/x-flac"})
            await response.prepare(request)
            try:
                for i in range(0,len(audio),8192):
                    await response.write(audio[i:i+8192])
                    await asyncio.sleep(.003)
                await stop.wait()
            except ConnectionError: pass
            return response
        app=web.Application()
        app.router.add_get("/source",upstream)
        async with TestServer(app) as source, ClientSession() as session:
            cfg=Config("192.168.1.10","192.168.1.20","media_player.google_group")
            cfg.host_ip="127.0.0.1"
            bridge=Bridge(cfg,session,"uuid:test")
            async with TestServer(bridge.app()) as server:
                cfg.http_port=server.port
                relay=Relay(cfg,session,str(source.make_url("/source")))
                bridge.relay=relay
                task=asyncio.create_task(relay.run())
                try:
                    await asyncio.wait_for(relay.ready.wait(),8)
                    self.assertFalse(relay.done)
                    self.assertTrue(relay.url.endswith(".flac"))
                    async with session.head(relay.url) as resp:
                        self.assertEqual(resp.status,200)
                        self.assertEqual(resp.headers["Content-Type"],"audio/flac")
                    async with session.get(relay.url) as one:
                        self.assertEqual(one.status,200)
                        self.assertEqual(await asyncio.wait_for(one.content.readexactly(42),5),relay.flac_header)
                        await asyncio.sleep(.2)
                        async with session.get(relay.url) as two:
                            self.assertEqual(two.status,200)
                            self.assertEqual(await asyncio.wait_for(two.content.readexactly(42),5),relay.flac_header)
                            self.assertGreaterEqual(relay.total_clients,2)
                    async with session.get(relay.url[:-4]+"mp3") as wrong:
                        self.assertEqual(wrong.status,404)
                finally:
                    stop.set()
                    task.cancel()
                    await asyncio.gather(task,return_exceptions=True)

if __name__=="__main__": unittest.main()
