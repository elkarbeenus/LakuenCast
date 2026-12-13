"""LakuenCast – Zustand und Steuerung (Geräte, Spiegeln, Casten)."""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import threading
import time
import urllib.parse

from . import desktop, mdns, proxy as proxymod
from .castv2 import CastDevice
from .config import Config
from .filecast import FileCast
from .playlist import Playlist
from .mirror import Mirror, session_problem
from .updater import Updater

log = logging.getLogger("lakuencast")


def _h(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def lan_ip_for(host: str) -> str:
    """Die eigene IP, unter der der Chromecast uns erreicht."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


class App:
    def __init__(self, port: int, config: Config | None = None):
        self.port = port
        self.config = config or Config()
        self.lock = threading.RLock()
        self.devices: dict[str, mdns.Device] = {}
        self.scanning = False
        self.selected_id: str | None = None
        self.cast: CastDevice | None = None
        self.mode = "idle"            # idle | starting | mirroring | casting
        self.title = ""
        self.message: str | None = None
        self.error: str | None = None
        self.mirror: Mirror | None = None
        self.quality = self.config["quality"] or "720p"
        self.file: FileCast | None = None
        self.source = ""              # was gerade läuft: "url" | "file" | "mirror"
        self.playlist = Playlist(self.config)
        self._pl_saved_at = 0.0
        self.next_seq = 0             # "Nächste Folge" auf der Handy-Fernbedienung
        self.power_requested: str | None = None
        self._xinput = None
        self.preview_proc = None
        now = time.time()
        self.sessions: dict[str, float] = {h: float(e) for h, e in (self.config["sessions"] or {}).items() if float(e) > now}
        self._lan_ip, self._lan_ip_at = "", 0.0
        self._pin_fails = 0
        self._pin_locked_until = 0.0
        self.proxy = proxymod.Proxy()
        self.finished_seq = 0         # zählt hoch, wenn eine gecastete Folge zu Ende ist
        self._finished_msid = None
        self.updater = Updater()
        self.show_requested = False   # zweiter Start → Fenster nach vorne holen

    # ---------------------------------------------------------------- Geräte

    def scan(self) -> None:
        with self.lock:
            if self.scanning:
                return
            self.scanning = True
        try:
            found = mdns.discover(timeout=3.0)
            with self.lock:
                for d in found:
                    self.devices[d.id] = d
                last = self.config["last_device"]
                if not self.selected_id and last in self.devices:
                    self.selected_id = last
                elif not self.selected_id and len(self.devices) == 1:
                    self.selected_id = next(iter(self.devices))
        except OSError as e:
            self.error = f"Suche im Netzwerk fehlgeschlagen: {e}"
        finally:
            self.scanning = False

    def scan_async(self) -> None:
        threading.Thread(target=self.scan, daemon=True).start()

    def add_manual(self, host: str) -> mdns.Device:
        port = 8009
        if host.count(":") == 1:
            host, p = host.split(":")
            port = int(p)
        if not host:
            raise ValueError("Bitte eine IP-Adresse eingeben")
        dev = mdns.Device(id=f"manual-{host}:{port}", name=host, host=host, port=port)
        with self.lock:
            self.devices[dev.id] = dev
        return dev

    def select(self, dev_id: str) -> None:
        with self.lock:
            if dev_id not in self.devices:
                raise ValueError("Unbekanntes Gerät")
            if self.selected_id != dev_id:
                self.stop()
                self._disconnect()
            self.selected_id = dev_id
            self.config.set(last_device=dev_id)

    def _device(self) -> mdns.Device:
        if not self.selected_id or self.selected_id not in self.devices:
            if len(self.devices) == 1:
                self.selected_id = next(iter(self.devices))
            else:
                raise RuntimeError("Bitte zuerst einen Chromecast auswählen.")
        return self.devices[self.selected_id]

    def _connect(self) -> CastDevice:
        dev = self._device()
        if self.cast and self.cast.connected and self.cast.host == dev.host:
            return self.cast
        self._disconnect()
        c = CastDevice(dev.host, dev.port, dev.name,
                       on_media_status=self._on_media_status, on_disconnect=self._on_disconnect)
        c.connect()
        self.cast = c
        return c

    def _disconnect(self) -> None:
        if self.cast:
            self.cast.close()
        self.cast = None

    def _on_disconnect(self) -> None:
        with self.lock:
            self.cast = None
            if self.mode in ("mirroring", "casting"):
                self.message = "Verbindung zum Chromecast verloren."
                self._stop_mirror()
                self.mode = "idle"

    def _on_media_status(self, st: dict) -> None:
        if self.mode == "casting" and st.get("playerState") == "IDLE" and st.get("idleReason") == "FINISHED":
            msid = st.get("mediaSessionId")
            if msid != self._finished_msid:
                self._finished_msid = msid
                if self.source == "file" and self.playlist.current >= 0:
                    # Wiedergabeliste: nächste Datei automatisch
                    idx = self.playlist.current
                    self.playlist.mark_done(idx)
                    self.playlist.save()
                    if idx + 1 < len(self.playlist.items):
                        log.info("Folge zu Ende – starte nächste aus der Liste (%d)", idx + 2)
                        threading.Thread(target=self._play_index_safe, args=(idx + 1,), daemon=True).start()
                else:
                    self.finished_seq += 1
                    log.info("Folge auf dem Fernseher zu Ende (%s)", self.finished_seq)
        if st.get("playerState") == "IDLE" and st.get("idleReason") == "ERROR":
            self.error = "Der Chromecast konnte das Video nicht abspielen."

    def base_url(self, host: str) -> str:
        return f"http://{lan_ip_for(host)}:{self.port}"

    # ---------------------------------------------------------------- Spiegeln

    def start_mirror(self, quality: str | None = None) -> None:
        with self.lock:
            problem = session_problem()
            if problem and "DISPLAY" in problem:
                raise RuntimeError(problem)
            self.stop()
            self.mode = "starting"
            self.error = None
            self.message = problem
            if quality:
                self.quality = quality
        try:
            cast = self._connect()
            self.config.set(quality=self.quality)
            m = Mirror(self.quality, low_latency=bool(self.config["low_latency"]), mute_pc=bool(self.config["mute_pc"]))
            m.start()
            self.mirror = m
            if not m.wait_ready():
                raise RuntimeError(m.error or "Livestream startet nicht")
            url = f"{self.base_url(cast.host)}/live/{m.stream_name}"
            ctype = "video/mp4" if m.low_latency else "application/x-mpegurl"
            cast.load(url, ctype, title="PC-Bildschirm (LakuenCast)", live=True)
            with self.lock:
                self.source = "mirror"
                self.mode = "mirroring"
                self.title = "Bildschirm wird gespiegelt"
                if not m.audio_source:
                    self.message = "Kein Ton gefunden – es wird nur das Bild übertragen."
        except Exception as e:
            with self.lock:
                self._stop_mirror()
                self.mode = "idle"
                self.error = str(e)
            raise

    def _stop_mirror(self) -> None:
        if self.mirror:
            self.mirror.stop()
        self.mirror = None
        if self.file:
            self.file.stop()
        self.file = None

    # ---------------------------------------------------------------- Datei senden

    def cast_file(self, path: str, start: float = 0, playlist_index: int = -1) -> None:
        with self.lock:
            self.stop()
            self.mode = "starting"
            self.error = None
            self.message = None
        try:
            fc = FileCast(path)
            cast = self._connect()
            fc.start()
            self.file = fc
            if fc.mode != "direct":
                self.message = ("Wird umgewandelt – Spulen geht nur im schon umgewandelten Teil."
                                if fc.mode == "transcode" else None)
            if not fc.wait_ready():
                raise RuntimeError(fc.error or "Datei startet nicht")
            url = f"{self.base_url(cast.host)}/file/{fc.name}"
            ctype = "video/mp4" if fc.mode == "direct" else "application/x-mpegurl"
            # Bei umgewandelten Dateien gibt es nur den schon fertigen Teil → dort nicht weit springen
            start_at = start if fc.mode == "direct" else 0
            cast.load(url, ctype, title=fc.title, live=False, start=start_at)
            with self.lock:
                self.source = "file"
                self.playlist.current = playlist_index
                self.playlist.save()
                self.mode = "casting"
                self.title = fc.title
        except Exception as e:
            with self.lock:
                self._stop_mirror()
                self.mode = "idle"
                self.error = str(e)
            raise

    # ---------------------------------------------------------------- Wiedergabeliste

    def playlist_add(self, paths: list[str], autoplay: bool = True) -> int:
        """Dateien/Ordner hinzufügen. Läuft gerade nichts, startet die erste neue Datei."""
        first = self.playlist.add(paths)
        if first < 0 and paths:
            raise ValueError("Keine (neuen) Videodateien gefunden.")
        if autoplay and first >= 0 and self.mode == "idle":
            threading.Thread(target=self._play_index_safe, args=(first,), daemon=True).start()
        return first

    def play_index(self, index: int) -> None:
        path = self.playlist.path(index)
        if not path:
            raise ValueError("Diese Folge gibt es nicht in der Liste.")
        self._remember_position()
        self.cast_file(path, start=self.playlist.resume_point(index), playlist_index=index)

    def _play_index_safe(self, index: int) -> None:
        try:
            self.play_index(index)
        except Exception as e:  # noqa: BLE001
            log.warning("Liste: %s", e)

    def playlist_step(self, delta: int) -> bool:
        idx = self.playlist.current
        if idx < 0 or self.source != "file":
            return False
        target = idx + delta
        if 0 <= target < len(self.playlist.items):
            if delta > 0:
                self.playlist.mark_done(idx)
            self.play_index(target)
            return True
        return False

    def next_any(self) -> None:
        """'Nächste Folge': in der Wiedergabeliste weiter, sonst über LakuenWatcher."""
        if not self.playlist_step(+1):
            self.request_next()

    def playlist_remove(self, index: int) -> None:
        if index == self.playlist.current and self.source == "file":
            self.stop()
        self.playlist.remove(index)

    def playlist_clear(self) -> None:
        if self.source == "file" and self.playlist.current >= 0:
            self.stop()
        self.playlist.clear()

    def _remember_position(self) -> None:
        if self.source == "file" and self.playlist.current >= 0 and self.mode == "casting" and self.cast:
            dur = (self.cast.media_status.get("media") or {}).get("duration")
            self.playlist.remember(self.playlist.current, self.current_time(), dur)
            self.playlist.save()

    # ---------------------------------------------------------------- Fernbedienung

    def lan_ip(self) -> str:
        if self.cast and self.cast.connected:
            try:
                return lan_ip_for(self.cast.host)
            except OSError:
                pass
        ips = mdns.local_ipv4s()
        return ips[0] if ips else "127.0.0.1"

    def remote_url(self) -> str:
        if not self._lan_ip or time.time() - self._lan_ip_at > 30:
            self._lan_ip, self._lan_ip_at = self.lan_ip(), time.time()
        return f"http://{self._lan_ip}:{self.port}/remote?k={self.config['remote_key']}"

    # ---------------------------------------------------------------- Handy-Verbindungen
    # Der QR-Code ist ein Einmal-Code: Beim Scannen bekommt das Handy eine eigene
    # Verbindung (5 Stunden gültig) und der QR-Code wird sofort ausgetauscht.

    SESSION_TTL = 5 * 3600

    def pair(self, code: str) -> str | None:
        import hmac
        with self.lock:
            if not code or not hmac.compare_digest(code, str(self.config["remote_key"])):
                return None
            return self._new_session()

    def pair_pin(self, pin: str) -> tuple[str | None, str]:
        """Verbinden mit dem 6-stelligen Code. Gibt (token, Fehlermeldung) zurück."""
        import hmac
        pin = "".join(ch for ch in str(pin) if ch.isdigit())
        with self.lock:
            now = time.time()
            if now < self._pin_locked_until:
                return None, f"Zu viele Versuche – bitte {int(self._pin_locked_until - now) + 1} s warten."
            if len(pin) == 6 and hmac.compare_digest(pin, str(self.config["pair_pin"])):
                self._pin_fails = 0
                return self._new_session(), ""
            self._pin_fails += 1
            if self._pin_fails >= 5:
                # Schutz gegen Durchprobieren: neuer Code und kurze Sperre
                self._pin_fails = 0
                self._pin_locked_until = now + 30
                self.config.new_remote_key()
                return None, "Zu viele falsche Versuche – der Code wurde gewechselt. Bitte 30 s warten."
            return None, "Falscher Code – schau aufs LakuenCast-Fenster am PC."

    def _new_session(self) -> str:
        import secrets
        self.config.new_remote_key()          # QR-Code und Zahlen-Code sind ab jetzt wertlos
        token = secrets.token_urlsafe(18)
        self.sessions[_h(token)] = time.time() + self.SESSION_TTL
        self._save_sessions()
        return token

    def session_ok(self, token: str) -> bool:
        if not token:
            return False
        now = time.time()
        with self.lock:
            gone = [t for t, exp in self.sessions.items() if exp <= now]
            for t in gone:
                del self.sessions[t]
            if gone:
                self._save_sessions()
            return _h(token) in self.sessions

    def session_expires(self, token: str) -> float:
        return self.sessions.get(_h(token), 0) if token else 0

    def expire_session(self, token: str) -> None:
        """Nur für Tests: Verbindung sofort ablaufen lassen."""
        self.sessions[_h(token)] = time.time() - 1

    def disconnect_phones(self) -> None:
        with self.lock:
            self.sessions.clear()
            self._save_sessions()
            self.config.new_remote_key()

    def _save_sessions(self) -> None:
        # Gespeichert, damit Handys verbunden bleiben, wenn LakuenCast neu startet
        # (Update, Energiesparmodus). Nur Prüfsummen, nie die Tokens selbst.
        self.config.set(sessions=dict(self.sessions))

    def phone_info(self) -> dict:
        now = time.time()
        live = [exp for exp in self.sessions.values() if exp > now]
        return {"count": len(live), "until": max(live) if live else 0}

    def power(self, action: str) -> None:
        """PC in den Energiesparmodus schicken oder herunterfahren (vom Handy aus)."""
        cmds = {"suspend": ["systemctl", "suspend"], "poweroff": ["systemctl", "poweroff"]}
        if action not in cmds:
            raise ValueError("Unbekannte Aktion")
        self.stop()
        self.power_requested = action
        if os.environ.get("LAKUENCAST_POWER_DRYRUN"):
            return

        def later():
            time.sleep(1.5)  # Antwort ans Handy geht vorher noch raus
            try:
                r = subprocess.run(cmds[action], capture_output=True, text=True, timeout=20)
                if r.returncode != 0:
                    self.error = ("PC lässt sich nicht " + ("schlafen legen" if action == "suspend" else "herunterfahren")
                                  + ": " + (r.stderr.strip() or "keine Berechtigung"))
            except (OSError, subprocess.TimeoutExpired) as e:
                self.error = f"Fehler: {e}"

        threading.Thread(target=later, daemon=True).start()

    def request_next(self) -> None:
        self.next_seq += 1

    def set_option(self, **kw) -> None:
        allowed = {k: bool(v) for k, v in kw.items() if k in ("mute_pc", "low_latency", "input_enabled")}
        self.config.set(**allowed)

    # ---------------------------------------------------------------- Maus & Tastatur (Handy)

    def get_xinput(self):
        from .xinput import XInput
        with self.lock:
            if self._xinput is None:
                self._xinput = XInput()
            return self._xinput

    # ---------------------------------------------------------------- Video casten

    def cast_url(self, url: str, headers: dict | None = None, title: str = "", start_at: float = 0) -> dict:
        if not url.startswith(("http://", "https://")):
            raise ValueError("Ungültige Video-Adresse")
        with self.lock:
            self.stop()
            self.mode = "starting"
            self.error = None
            self.message = None
        try:
            cast = self._connect()
            sess = self.proxy.new_session(headers)
            base = self.base_url(cast.host)

            # Vorab prüfen, was es ist (und ob der Hoster uns das Video gibt)
            resp = self.proxy.open(sess, url, range_header="bytes=0-")
            status = getattr(resp, "status", None) or resp.getcode()
            if status >= 400:
                raise RuntimeError(f"Der Hoster gibt das Video nicht heraus (HTTP {status}).")
            ctype = resp.headers.get("Content-Type", "")
            head = resp.read(512)
            playlist_text = None
            if proxymod.is_playlist(url, ctype, head):
                playlist_text = (head + resp.read()).decode("utf-8", "replace")
            resp.close()

            seg_fmt = None
            if playlist_text is not None:
                content_type = "application/x-mpegurl"
                name = "index.m3u8"
                seg_fmt = proxymod.segment_format(playlist_text)
                if seg_fmt is None and "#EXT-X-STREAM-INF" in playlist_text:
                    # Master-Playlist: erste Variante anschauen
                    for line in playlist_text.splitlines():
                        if line.strip() and not line.startswith("#"):
                            sub = urllib.parse.urljoin(url, line.strip())
                            try:
                                r2 = self.proxy.open(sess, sub)
                                seg_fmt = proxymod.segment_format(r2.read(65536).decode("utf-8", "replace"))
                                r2.close()
                            except Exception:  # noqa: BLE001
                                pass
                            break
            else:
                content_type = ctype.split(";")[0].strip() if ctype.startswith(("video/", "audio/")) else "video/mp4"
                name = "video.mp4"

            proxied = proxymod.Proxy.make_url(base, sess.token, url, name)
            cast.load(proxied, content_type, title=title or "LakuenCast", live=False, hls_segment_format=seg_fmt,
                      start=start_at)
            with self.lock:
                self.source = "url"
                self.mode = "casting"
                self.title = title or "Video"
            return {"ok": True}
        except Exception as e:
            with self.lock:
                self.mode = "idle"
                self.error = str(e)
            raise

    # ---------------------------------------------------------------- Steuerung

    def stop(self) -> None:
        with self.lock:
            self._remember_position()
            was = self.mode
            self._stop_mirror()
            if self.cast and self.cast.connected and was in ("mirroring", "casting", "starting"):
                try:
                    self.cast.stop_app()
                except Exception:  # noqa: BLE001
                    pass
            self.mode = "idle"
            self.title = ""
            self.source = ""

    def pause(self):
        if self.cast:
            self.cast.pause()

    def play(self):
        if self.cast:
            self.cast.play()

    def current_time(self) -> float:
        """Aktuelle Position, zwischen zwei Meldungen des Chromecasts hochgerechnet."""
        if not self.cast:
            return 0.0
        st = self.cast.media_status or {}
        cur = float(st.get("currentTime") or 0)
        if st.get("playerState") == "PLAYING" and self.cast.media_status_at:
            cur += (time.time() - self.cast.media_status_at) * float(st.get("playbackRate") or 1)
        dur = (st.get("media") or {}).get("duration")
        return min(cur, float(dur)) if dur else cur

    def seek_relative(self, seconds: float):
        if self.cast:
            self.seek_to(self.current_time() + seconds)

    def seek_to(self, seconds: float):
        if not self.cast:
            return
        dur = (self.cast.media_status.get("media") or {}).get("duration")
        target = max(0.0, float(seconds))
        if dur:
            target = min(target, float(dur) - 1)
        self.cast.seek(target)
        # sofort anzeigen, auch bevor der Chromecast antwortet
        self.cast.media_status["currentTime"] = target
        self.cast.media_status_at = time.time()

    def set_volume(self, level: float):
        cast = self._connect()
        cast.set_volume(level)

    # ---------------------------------------------------------------- Status

    def _playlist_status(self, media: dict) -> dict:
        # Stelle der laufenden Folge regelmäßig merken (alle 10 s speichern)
        if self.source == "file" and self.playlist.current >= 0 and media.get("currentTime"):
            self.playlist.remember(self.playlist.current, media["currentTime"], media.get("duration"))
            if time.time() - self._pl_saved_at > 10:
                self._pl_saved_at = time.time()
                self.playlist.save()
        d = self.playlist.to_dict()
        if self.source != "file":
            d["current"] = -1
        return d

    def status(self) -> dict:
        with self.lock:
            media = {}
            volume = {}
            if self.cast and self.cast.connected:
                st = self.cast.media_status or {}
                media = {
                    "playerState": st.get("playerState"),
                    "idleReason": st.get("idleReason"),
                    "currentTime": self.current_time() if st else None,
                    "duration": (st.get("media") or {}).get("duration"),
                }
                volume = self.cast.volume
            sel = self.devices.get(self.selected_id) if self.selected_id else None
            return {
                "app": "LakuenCast",
                "mode": self.mode,
                "title": self.title,
                "message": self.message,
                "error": self.error,
                "scanning": self.scanning,
                "devices": [d.to_dict() for d in self.devices.values()],
                "selected": sel.to_dict() if sel else None,
                "connected": bool(self.cast and self.cast.connected),
                "media": media,
                "volume": volume,
                "quality": self.quality,
                "finishedSeq": self.finished_seq,
                "nextSeq": self.next_seq,
                "phones": self.phone_info(),
                "options": {"mute_pc": bool(self.config["mute_pc"]), "low_latency": bool(self.config["low_latency"]),
                            "input_enabled": bool(self.config["input_enabled"])},
                "pcMuted": bool(self.mirror and self.mirror.pc_muted),
                "file": {"title": self.file.title, "mode": self.file.mode} if self.file else None,
                "source": self.source,
                "playlist": self._playlist_status(media),
                "autostart": desktop.autostart_enabled(),
                "update": self.updater.to_dict(),
                "sessionHint": session_problem(),
                "time": time.time(),
            }
