#!/usr/bin/env python3
"""Inventaire reprenable et estimation du scan Confluence AI Sentinel.

Python 3.10+, Docker et JDK 25 (java dans le PATH). Exécuter sur l'hôte
du déploiement. Le script lit PostgreSQL par psql dans le conteneur et
réutilise le parseur du JAR de l'API. Il ne lance aucun détecteur.

  python estimate-scan.py --historique
  python estimate-scan.py                     # demande le jeton Confluence
  python estimate-scan.py --rapport           # actualise les temps sans réinventorier
  python estimate-scan.py --rapport --suivre 60

CONFLUENCE_TOKEN : jeton PAT Data Center (Bearer) ou jeton Cloud (Basic).
CONFLUENCE_USER : active Basic avec cet utilisateur (obligatoire sur Cloud
si l'utilisateur n'est pas renseigné dans AI Sentinel).
CONFLUENCE_URL : URL de base facultative, contexte /wiki ou /confluence inclus.
Le client HTTPS charge les autorités du système et le fichier corporate-ca.pem
qui accompagne le magasin de certificats monté dans l'API. SSL_CERT_FILE
permet de spécifier un autre fichier PEM.
"""
import argparse
import base64
import contextlib
import getpass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from http.client import IncompleteRead
from urllib import error, parse, request
from uuid import uuid4
from zipfile import BadZipFile, ZipFile


# Le déploiement « trio » construit un texte dédié à l'analyse des tableaux.
# Utiliser ses classes évite de réimplémenter le nettoyage HTML et les formats Office.
JAVA = r"""
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import ch.qos.logback.classic.Level;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;
import org.slf4j.LoggerFactory;
import org.apache.tika.config.TikaConfig;
import org.apache.tika.mime.MediaType;
import org.apache.tika.parser.CompositeParser;
import org.apache.tika.parser.pdf.PDFParser;
import org.apache.tika.parser.pdf.PDFParserConfig.OCR_STRATEGY;
import pro.softcom.aisentinel.application.pii.reporting.service.parser.HtmlContentParser;
import pro.softcom.aisentinel.domain.confluence.*;
import pro.softcom.aisentinel.infrastructure.confluence.adapter.out.TikaAttachmentTextExtractorAdapter;
import pro.softcom.aisentinel.infrastructure.document.config.TextQualityThresholds;
import pro.softcom.aisentinel.infrastructure.document.validator.TextQualityValidator;

class CountText {
    public static void main(String[] args) throws Exception {
        var out = System.out;
        System.setOut(System.err);
        var html = new HtmlContentParser();
        var thresholds = new TextQualityThresholds();
        // Respecter les overrides Spring usuels appliqués au conteneur.
        for (var method : thresholds.getClass().getMethods()) {
            if (!method.getName().startsWith("set") || method.getParameterCount() != 1) continue;
            String key = "DOCUMENT_TEXTQUALITY_" + method.getName().substring(3).toUpperCase(Locale.ROOT);
            String value = System.getenv(key);
            if (value != null) {
                if (method.getParameterTypes()[0] == int.class) method.invoke(thresholds, Integer.parseInt(value));
                else method.invoke(thresholds, Double.parseDouble(value));
            }
        }
        var extractor = new TikaAttachmentTextExtractorAdapter(new TextQualityValidator(thresholds));
        var logger = (ch.qos.logback.classic.Logger) LoggerFactory.getLogger(extractor.getClass());
        var warnings = new ListAppender<ILoggingEvent>();
        warnings.start();
        logger.setLevel(Level.WARN);
        logger.setAdditive(false);
        logger.addAppender(warnings);
        var parsers = (CompositeParser) TikaConfig.getDefaultConfig().getParser();
        var pdf = parsers.getParsers().get(MediaType.application("pdf"));
        if (!(pdf instanceof PDFParser parser) || parser.getPDFParserConfig().getOcrStrategy() != OCR_STRATEGY.NO_OCR)
            throw new IOException("Configuration PDF sans OCR indisponible");
        var input = new DataInputStream(new BufferedInputStream(System.in));
        out.println(String.join(",", new TreeSet<>(AttachmentTypeFilter.getSupportedExtensions())));
        while (true) {
            int tagLength;
            try { tagLength = input.readUnsignedShort(); } catch (EOFException end) { return; }
            String tag = new String(input.readNBytes(tagLength), StandardCharsets.UTF_8);
            int length = input.readInt();
            byte[] data = input.readNBytes(length);
            if (data.length != length) throw new EOFException();
            try {
                if ("page".equals(tag)) {
                    String content = html.extractContent(new String(data, StandardCharsets.UTF_8)).analysisText();
                    out.println(content.isBlank() ? 0 : content.length());
                    continue;
                }
                String[] fields = tag.split("\\|", 2);
                String ext = fields[0];
                var info = new AttachmentInfo("document." + ext, ext, fields.length > 1 ? fields[1] : "", "");
                if (Set.of("pdf","docx","pptx","xlsx","odt","ods","odp").contains(ext)) {
                    boolean signature = ext.equals("pdf")
                        ? new String(data, 0, Math.min(1024, length), StandardCharsets.ISO_8859_1).contains("%PDF-")
                        : length > 3 && data[0] == 'P' && data[1] == 'K';
                    if (!signature) throw new IOException("signature");
                }
                warnings.list.clear();
                var result = extractor.extract(info, data);
                if (result.isEmpty() && warnings.list.stream().anyMatch(e -> e.getMessage().contains("[ERROR]")))
                    throw new IOException("extraction");
                out.println(result.isPresent() ? result.get().analysisText().length() : 0);
            } catch (Exception failure) { out.println("ERROR " + failure.getClass().getSimpleName()); }
        }
    }
}
"""

TIKA_CONFIG = """<properties><parsers>
<parser class="org.apache.tika.parser.DefaultParser">
  <parser-exclude class="org.apache.tika.parser.ocr.TesseractOCRParser"/>
  <parser-exclude class="org.apache.tika.parser.pdf.PDFParser"/>
</parser>
<parser class="org.apache.tika.parser.pdf.PDFParser"><params>
  <param name="ocrStrategy" type="string">no_ocr</param>
  <param name="extractInlineImages" type="bool">false</param>
</params></parser>
</parsers></properties>"""


class Problem(Exception):
    pass


def utc_epoch(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("horodatage sans fuseau")
    return dt.timestamp()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def rows(args, sql, **params):
    cmd = ["docker", "exec", "-i", "-e", "PGCLIENTENCODING=UTF8", args.db_container,
           "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", args.db_user, "-d", args.db_name]
    for name, value in params.items():
        cmd.extend(["-v", f"{name}={value}"])
    result = subprocess.run(cmd, input=("BEGIN READ ONLY;\n" + sql + ";\nCOMMIT;\n").encode(),
                            stdout=subprocess.PIPE, check=True)
    return [json.loads(line) for line in result.stdout.split(b"\n") if line.strip()]


def resolve_scope(args):
    scan = args.scan
    if not scan:
        latest = rows(args, "SELECT to_json(scan_id) FROM scan_events ORDER BY occurred_at DESC LIMIT 1")
        if not latest:
            raise Problem("Aucun événement enregistré.")
        scan = latest[0]
    scope = rows(args, """SELECT to_json(space_key) FROM scan_checkpoints
                          WHERE scan_id=:'scan' ORDER BY space_key""", scan=scan)
    if args.space and scope and set(args.space) - set(scope):
        raise Problem("Un espace demandé ne fait pas partie du scan sélectionné.")
    if not scope and not args.space:
        raise Problem("Périmètre introuvable dans les checkpoints. Indiquer --space pour chaque espace.")
    return scan, sorted(set(args.space or scope))


def read_history(args, scan):
    return rows(args, """SELECT json_build_array(space_key, event_type, page_id, attachment_name,
                           extract(epoch from occurred_at)::double precision)
        FROM scan_events WHERE scan_id=:'scan' AND space_key IS NOT NULL
          AND event_type IN ('start','pageStart','item','attachmentItem','scanError','pageComplete','complete')
        ORDER BY occurred_at, event_seq""", scan=scan)


def stored_volume(args, scan, scope):
    return rows(args, """SELECT json_build_array(coalesce(sum(page_chars),0),coalesce(sum(attachment_chars),0))
        FROM scan_space_stats WHERE scan_id=:'scan'
        AND space_key IN (SELECT json_array_elements_text(:'scope'::json))""",
                scan=scan, scope=json.dumps(scope))[0]


def intervals_seconds(intervals):
    end = float("-inf")
    seconds = 0.0
    for left, right in sorted(intervals):
        seconds += max(0, right - max(end, left))
        end = max(end, right)
    return seconds


def history(events, spaces):
    """Un start par (re)démarrage d'espace. Les trous entre sessions sont exclus."""
    windows, sessions, done = [], {}, {}
    timed_items = set()
    starts = errors = 0
    missing_start = set()
    for space, kind, page, name, stamp in events:
        if space not in spaces:
            continue
        if kind == "start":
            starts += 1
            if space in sessions:
                windows.append(sessions[space])
            sessions[space] = [stamp, stamp]
        elif space in sessions:
            sessions[space][1] = stamp
        else:
            missing_start.add(space)
        if kind == "scanError":
            errors += 1
        if kind in ("item", "attachmentItem") and page is not None:
            key = (space, str(page), digest(name) if kind == "attachmentItem" and name else "")
            if kind == "item" or name:
                done[key] = stamp
                if space in sessions:
                    timed_items.add(key)
    return done, intervals_seconds(windows + list(sessions.values())), starts, errors, missing_start, timed_items


class Redirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new and parse.urlsplit(req.full_url).netloc != parse.urlsplit(new.full_url).netloc:
            new.remove_header("Authorization")
        if new and req.full_url.startswith("https:") and not new.full_url.startswith("https:"):
            raise Problem("Redirection HTTPS vers HTTP refusée.")
        return new


def tls_context(api_container):
    context = ssl.create_default_context()
    pem = os.environ.get("SSL_CERT_FILE")
    if not pem:
        mount = subprocess.run(
            ["docker", "inspect", "--format", '{{range .Mounts}}{{if eq .Destination "/etc/ssl/certs/corporate-cacerts"}}{{println .Source}}{{end}}{{end}}', api_container],
            capture_output=True, encoding="utf-8",
        )
        if mount.returncode == 0 and mount.stdout.strip():
            bundled = Path(mount.stdout.strip()).with_name("corporate-ca.pem")
            if bundled.is_file():
                pem = str(bundled)
    if pem:
        try:
            context.load_verify_locations(cafile=pem)
        except (OSError, ValueError) as exc:
            raise Problem(f"Fichier de certificats HTTPS illisible ({pem}) : {exc}") from exc
    return context


def failure_reason(exc):
    if isinstance(exc, error.HTTPError):
        return f"HTTP {exc.code} {exc.reason}"
    reason = exc.reason if isinstance(exc, error.URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return f"certificat TLS refusé ({reason.verify_message}). Vérifier les autorités dans SSL_CERT_FILE."
    return str(reason) or type(reason).__name__


class Confluence:
    def __init__(self, base, authorization, context=None):
        self.base = base.rstrip("/")
        self.auth = authorization
        self.opener = request.build_opener(Redirect(), request.HTTPSHandler(context=context))

    def link(self, link, current=None):
        origin = parse.urlsplit(self.base)
        if link.startswith("/") and not link.startswith("//"):
            prefix = origin.path.rstrip("/")
            if prefix and not (link == prefix or link.startswith(prefix + "/")):
                link = prefix + link
        url = parse.urljoin(current or self.base + "/", link)
        dest = parse.urlsplit(url)
        if (dest.scheme, dest.netloc) != (origin.scheme, origin.netloc):
            raise Problem("Lien Confluence hors de l'origine configurée.")
        return url

    def get(self, url, json_data=False):
        headers = {"Authorization": self.auth, "Accept": "application/json" if json_data else "*/*"}
        for attempt in range(4):
            try:
                with self.opener.open(request.Request(url, headers=headers), timeout=90) as resp:
                    if "/login" in parse.urlsplit(resp.geturl()).path.lower() and resp.geturl() != url:
                        raise Problem("Confluence a redirigé la lecture vers une page de connexion.")
                    data = resp.read()
                    mime = resp.headers.get_content_type()
                if json_data:
                    if "json" not in mime:
                        raise Problem("Réponse Confluence non JSON. Vérifier l'URL et le jeton.")
                    return json.loads(data)
                return data, mime
            except error.HTTPError as exc:
                if exc.code == 401:
                    raise Problem("Confluence a refusé l'authentification (HTTP 401). Vérifier le jeton.") from exc
                if exc.code not in (429, 502, 503, 504) or attempt == 3:
                    raise
                delay = exc.headers.get("Retry-After", "")
                time.sleep(min(60, int(delay)) if delay.isdigit() else 2 ** attempt)
            except (error.URLError, TimeoutError, IncompleteRead) as exc:
                reason = exc.reason if isinstance(exc, error.URLError) else exc
                if isinstance(reason, ssl.SSLCertVerificationError) or (json_data and attempt == 3):
                    host = parse.urlsplit(url).hostname
                    raise Problem(f"Connexion à {host} impossible : {failure_reason(exc)}") from exc
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)

    def check_access(self, space):
        params = parse.urlencode(dict(spaceKey=space, type="page", status="current", limit=1))
        try:
            response = self.get(self.link("rest/api/content?" + params), json_data=True)
        except error.HTTPError as exc:
            if exc.code in (403, 404):
                # L'inventaire signale ces erreurs par espace. Les autres peuvent être accessibles.
                return
            raise Problem(f"Vérification de l'accès à Confluence : {failure_reason(exc)}") from exc
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise Problem("La liste de pages reçue est invalide. Vérifier l'URL Confluence.")

    def listing(self, path, **params):
        url = self.link(path + "?" + parse.urlencode(dict(params, limit=50)))
        seen = set()
        while url:
            if url in seen:
                raise Problem("Boucle dans la pagination Confluence.")
            seen.add(url)
            response = self.get(url, json_data=True)
            yield from response["results"]
            following = response["_links"].get("next")
            url = self.link(following, url) if following else None


@contextlib.contextmanager
def extractor(args):
    with tempfile.TemporaryDirectory(prefix="sentinel-eta-") as temp:
        folder = Path(temp)
        jar = args.api_jar or folder / "api.jar"
        if not args.api_jar:
            subprocess.run(["docker", "cp", args.api_container + ":/app/app.jar", str(jar)], check=True)
        signature = hashlib.sha256()
        with ZipFile(jar) as archive:
            for entry in archive.infolist():
                name = entry.filename
                if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
                    target = folder / "lib" / Path(name).name
                elif name.startswith("BOOT-INF/classes/pro/") and name.endswith(".class"):
                    target = folder / "classes" / name.removeprefix("BOOT-INF/classes/")
                else:
                    continue
                if not target.resolve().is_relative_to(folder):
                    raise Problem("Entrée JAR invalide.")
                signature.update(f"{name}:{entry.CRC}".encode())
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
        java_file = folder / "CountText.java"
        java_file.write_text(JAVA, encoding="utf-8")
        (folder / "tika.xml").write_text(TIKA_CONFIG, encoding="utf-8")
        (folder / "log.xml").write_text('<configuration><root level="OFF"/></configuration>', encoding="utf-8")
        env = os.environ.copy()
        env.pop("CONFLUENCE_TOKEN", None)
        if not args.api_jar:
            # Les seuls paramètres importés sont les seuils numériques de qualité.
            keys = ["DOCUMENT_TEXTQUALITY_" + k for k in ("MINTEXTLENGTH", "MINALPHANUMERICRATIO",
                    "MINSPACERATIO", "MINPRINTABLERATIO", "MAXSPECIALCHARRATIO", "MINLENGTHFORSPACECHECK")]
            query = 'for key do if val=$(printenv "$key"); then echo "$key=$val"; fi; done'
            values = subprocess.check_output(["docker", "exec", args.api_container, "sh", "-c", query, "sh", *keys])
            for line in values.decode().splitlines():
                key, value = line.split("=", 1)
                env[key] = value
        signature.update(repr(sorted((k,v) for k,v in env.items() if k.startswith("DOCUMENT_TEXTQUALITY_"))).encode())
        signature.update((JAVA + TIKA_CONFIG).encode())
        cmd = ["java", "-Dtika.config=" + str(folder / "tika.xml"),
               "-Dlogback.configurationFile=" + str(folder / "log.xml"), "-cp",
               os.pathsep.join([str(folder / "classes"), str(folder / "lib" / "*")]), str(java_file)]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        try:
            formats = proc.stdout.readline().decode().strip().split(",")
            if "pdf" not in formats:
                raise Problem("Initialisation du parseur impossible. Vérifier le JDK 25 et le JAR de l'API trio.")

            def count(tag, data):
                tag = tag.encode()
                if len(data) > 2**31 - 1:
                    raise ValueError("document trop volumineux pour le parseur Java")
                try:
                    proc.stdin.write(struct.pack(">H", len(tag)) + tag + struct.pack(">i", len(data)))
                    proc.stdin.write(data)
                    proc.stdin.flush()
                    reply = proc.stdout.readline().decode().strip()
                except BrokenPipeError as exc:
                    raise Problem("Processus Java arrêté. Le comptage pourra reprendre depuis le cache.") from exc
                if reply.startswith("ERROR "):
                    raise ValueError(reply)
                if not reply.isdecimal():
                    raise Problem("Le processus Java d'extraction s'est arrêté.")
                return int(reply)

            yield set(formats), count, signature.hexdigest()
        finally:
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()


def open_cache(path, identity):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS state(
            id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL, run TEXT,
            rules TEXT, finished INTEGER DEFAULT 0, listing_errors INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS items(
            space TEXT, kind TEXT, id TEXT, parent TEXT, name_hash TEXT, version TEXT,
            modified REAL, chars INTEGER, status TEXT, run TEXT,
            PRIMARY KEY(space,kind,id));
    """)
    with db:
        db.execute("INSERT OR IGNORE INTO state(id,identity) VALUES (1,?)", (identity,))
        if db.execute("SELECT identity FROM state").fetchone()[0] != identity:
            raise Problem("Ce cache correspond à un autre scan, périmètre ou serveur. Choisir un autre --cache.")
    return db


def guard(db, run):
    # Sérialise les écrivains, y compris si une nouvelle invocation reprend pendant l'ancienne.
    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT run FROM state").fetchone()[0] != run:
        raise Problem("Une autre invocation a repris cet inventaire.")


def record(db, run, reuse, space, kind, obj, parent, measure):
    item_id = str(obj["id"])
    version = obj.get("version") or {}
    number = str(version.get("number") or "")
    when = version.get("when")
    modified = utc_epoch(when) if when else None
    name_hash = digest(obj["title"]) if kind == "attachment" else ""
    key = (space, kind, item_id)
    cached = db.execute("""SELECT chars,status FROM items WHERE space=? AND kind=? AND id=?
            AND version=? AND modified IS ? AND name_hash=? AND status<>'unknown'""",
                        (*key, number, modified, name_hash)).fetchone()
    if reuse and number and cached:
        chars, status = cached
    else:
        try:
            chars, status = measure()
        except (ValueError, KeyError, OSError, IncompleteRead) as exc:
            print(f"  À vérifier : {space}, {kind} {item_id} ({failure_reason(exc)})", file=sys.stderr)
            chars, status = None, "unknown"
    with db:
        guard(db, run)
        db.execute("INSERT OR REPLACE INTO items VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (*key, parent, name_hash, number, modified, chars, status, run))


def inventory(db, source, scope, parser):
    formats, count, signature = parser
    run = datetime.now(timezone.utc).isoformat(timespec="seconds") + "|" + uuid4().hex
    with db:
        db.execute("BEGIN IMMEDIATE")
        same_rules = db.execute("SELECT rules FROM state").fetchone()[0] == signature
        if not same_rules:
            db.execute("DELETE FROM items")
        db.execute("UPDATE state SET run=?,rules=?,finished=0,listing_errors=0", (run, signature))
    errors = 0

    def issue(space, page, exc):
        nonlocal errors
        errors += 1
        print(f"  Liste incomplète : espace {space}, page {page} ({failure_reason(exc)})", file=sys.stderr)

    def attachment(att):
        ext = Path(att["title"]).suffix.lower().lstrip(".")
        if ext not in formats:
            return 0, "format"
        url = source.link(att["_links"]["download"])
        url_parts = parse.urlsplit(url)
        query = dict(parse.parse_qsl(url_parts.query, keep_blank_values=True))
        version = (att.get("version") or {}).get("number")
        if version and "version" in query and query["version"] != str(version):
            raise ValueError("le lien de téléchargement pointe vers une autre version")
        if version and "version" not in query:
            url = parse.urlunsplit(url_parts._replace(query=parse.urlencode(dict(query, version=version))))
        data, mime = source.get(url)
        if mime == "text/html" and ext not in ("htm", "html"):
            raise ValueError("réponse HTML inattendue")
        if not data and ext not in ("txt", "csv", "htm", "html"):
            raise ValueError("document vide ou illisible")
        media = (att.get("metadata") or {}).get("mediaType") or mime
        chars = count(ext + "|" + media, data)
        return chars, "text" if chars else "no_text"

    def page_chars(page):
        detail = page
        if "storage" not in (page.get("body") or {}):
            path = "rest/api/content/" + parse.quote(str(page["id"]), safe="") + "?expand=body.storage,version"
            detail = source.get(source.link(path), json_data=True)
            if (detail.get("version") or {}).get("number") != (page.get("version") or {}).get("number"):
                raise ValueError("page modifiée pendant la lecture")
        return count("page", detail["body"]["storage"]["value"].encode()), "text"

    for index, space in enumerate(scope, 1):
        try:
            for page in source.listing("rest/api/content", spaceKey=space, type="page", status="current",
                                       expand="version" if same_rules else "body.storage,version"):
                page_id = str(page["id"])
                record(db, run, same_rules, space, "page", page, page_id,
                       lambda: page_chars(page))
                try:
                    path = "rest/api/content/" + parse.quote(page_id, safe="") + "/child/attachment"
                    for att in source.listing(path, expand="version,metadata"):
                        record(db, run, same_rules, space, "attachment", att, page_id, lambda: attachment(att))
                except (OSError, IncompleteRead, KeyError, ValueError) as exc:
                    issue(space, page_id, exc)
        except (OSError, IncompleteRead, KeyError, ValueError) as exc:
            issue(space, "—", exc)
        print(f"Inventaire {index}/{len(scope)} espaces : {space}", file=sys.stderr, flush=True)
    with db:
        guard(db, run)
        db.execute("UPDATE state SET finished=1,listing_errors=?", (errors,))
        if not errors:
            db.execute("DELETE FROM items WHERE run<>?", (run,))


def elapsed(seconds):
    hours, secs = divmod(round(seconds), 3600)
    mins, secs = divmod(secs, 60)
    return f"{hours} h {mins:02} min {secs:02} s"


def num(value):
    return f"{value:,}".replace(",", " ")


def report(db, events, scope, scan, counters=None):
    done, active, starts, errors, missing_start, timed_items = history(events, set(scope))
    print(f"Scan {scan} | {len(scope)} espace(s) | {starts} démarrage(s) ou reprise(s)")
    print(f"Historique : {num(len(done))} éléments distincts avec résultat, {num(errors)} événements d'erreur.")
    print(f"Temps actif observé jusqu'au dernier événement : {elapsed(active)}.")
    if not db:
        if counters is not None:
            pages, attachments = counters
            print(f"Compteurs cumulés AI Sentinel : pages {num(pages)}, pièces jointes {num(attachments)},"
                  f" soit {num(pages+attachments)} caractères enregistrés (retraitements possibles).")
            if active > 0 and not missing_start:
                print(f"Débit indicatif sur ces compteurs : {(pages + attachments) / active:.1f} caractères/s.")
            print("L'inventaire permet de confirmer les versions traitées et de calculer le reste.")
        return
    with db:
        db.execute("BEGIN")
        run, finished, incomplete_lists = db.execute("SELECT run,finished,listing_errors FROM state").fetchone()
        items = db.execute("""SELECT space,kind,parent,name_hash,version,modified,chars,status
                              FROM items WHERE run=?""", (run,))
        pages = attachments = completed = timed_chars = no_text = skipped = unknown = unverified = 0
        matched = set()
        for space, kind, parent, name, version, modified, chars, status in items:
            if status == "unknown":
                unknown += 1
                continue
            if status == "format":
                skipped += 1
                continue
            if kind == "page":
                pages += chars
            else:
                attachments += chars
                no_text += status == "no_text"
            key = (space, parent, name)
            when = done.get(key)
            if when is None or key in matched:
                continue
            if (modified is None and version != "1") or (modified is not None and modified > when):
                unverified += 1
                continue
            matched.add(key)
            completed += chars
            if key in timed_items:
                timed_chars += chars
    total = pages + attachments
    complete = finished and not incomplete_lists and not unknown
    if run and "|" in run:
        observed = datetime.fromisoformat(run.split("|", 1)[0]).astimezone()
        print(f"Inventaire démarré le {observed:%d.%m.%Y à %H:%M %z}.")
    print(f"Inventaire {'complet' if complete else 'partiel'} : {num(total)} caractères"
          f" (pages {num(pages)}, pièces jointes {num(attachments)}).")
    print(f"Pièces jointes exclues : format ignoré {num(skipped)}, sans texte admissible {num(no_text)}.")
    if unverified:
        print(f"{num(unverified)} version(s) modifiée(s) ou invérifiable(s) depuis le résultat, à retraiter.")
    print(f"Caractères dont l'analyse est confirmée pour la version inventoriée : {num(completed)}.")
    if not complete:
        print(f"Durée totale et temps restant en attente : {unknown} fichier(s) à vérifier, "
              f"{incomplete_lists} liste(s) incomplète(s). Relancer l'inventaire.")
        return False
    remaining = total - completed
    print(f"Reste à analyser : {num(remaining)} caractères.")
    if timed_chars and active > 0:
        rate = timed_chars / active
        eta = remaining / rate
        untimed = (completed - timed_chars) / rate
        if missing_start:
            print("Certaines sessions ont un début manquant. Leur durée est extrapolée au débit des sessions datées.")
        print(f"Débit effectif : {rate:.1f} caractères/s. Temps restant estimé : {elapsed(eta)}."
              f" Durée totale active estimée : {elapsed(active + untimed + eta)}.")
    elif remaining == 0:
        print(f"Temps restant estimé : 0 s. Temps actif observé : {elapsed(active)}.")
    else:
        print("Débit et durées indisponibles : historique actif ou volume confirmé insuffisant.")
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--historique", action="store_true", help="lire les événements du scan seulement")
    mode.add_argument("--rapport", action="store_true", help="réutiliser le dernier inventaire")
    p.add_argument("--suivre", type=int, metavar="SECONDES", help="intervalle entre deux rapports")
    p.add_argument("--scan", help="identifiant du scan (par défaut, dernier événement)")
    p.add_argument("--space", action="append", help="restreindre à un espace du scan, répétable")
    p.add_argument("--cache", type=Path, help="fichier SQLite (par défaut, cache utilisateur par scan/périmètre)")
    p.add_argument("--api-jar", type=Path, help="JAR Spring Boot de la version déployée (défaut : docker cp)")
    p.add_argument("--api-container", default="pii-reporting-api")
    p.add_argument("--db-container", default="ai-sentinel-db-prod")
    p.add_argument("--db-user", default="postgres")
    p.add_argument("--db-name", default="ai-sentinel")
    args = p.parse_args()
    if args.suivre is not None and args.suivre < 1:
        p.error("--suivre doit être positif")
    scan, scope = resolve_scope(args)
    with contextlib.ExitStack() as stack:
        db = None
        if not args.historique:
            settings = rows(args, """SELECT json_build_array(base_url,deployment_type,username)
                                     FROM confluence_connection_config ORDER BY updated_at DESC LIMIT 1""")
            if not settings:
                raise Problem("Configuration Confluence absente dans AI Sentinel.")
            base, deployment, user = settings[0]
            base = (os.environ.get("CONFLUENCE_URL") or base).rstrip("/")
            identity = json.dumps([base, scan, scope], ensure_ascii=False)
            root = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or Path.home()/".cache")
            cache = args.cache or root / "AI-Sentinel" / ("inventaire-" + digest(identity)[:20] + ".sqlite")
            if args.rapport and not cache.is_file():
                raise Problem("Inventaire absent pour ce scan et ce périmètre. Lancer une fois sans --rapport.")
            print(f"Cache : {cache}", file=sys.stderr)
            db = stack.enter_context(contextlib.closing(open_cache(cache, identity)))
            if not args.rapport:
                token = os.environ.get("CONFLUENCE_TOKEN")
                if not token:
                    if not sys.stdin.isatty():
                        raise Problem("Définir CONFLUENCE_TOKEN ou utiliser un terminal interactif.")
                    token = getpass.getpass("Jeton Confluence (saisie masquée) : ")
                if not token:
                    raise Problem("Jeton vide.")
                login = os.environ.get("CONFLUENCE_USER") or (user if deployment == "CLOUD" else None)
                if deployment == "CLOUD" and not login:
                    raise Problem("Définir CONFLUENCE_USER pour le compte Cloud.")
                auth = "Basic " + base64.b64encode(f"{login}:{token}".encode()).decode() if login else "Bearer " + token
                context = tls_context(args.api_container) if parse.urlsplit(base).scheme == "https" else None
                source = Confluence(base, auth, context)
                source.check_access(scope[0])
                with extractor(args) as parser:
                    inventory(db, source, scope, parser)
        while True:
            counters = stored_volume(args, scan, scope) if args.historique else None
            result = report(db, read_history(args, scan), scope, scan, counters)
            if not args.suivre or result is False:
                return 2 if result is False else 0
            sys.stdout.flush()
            time.sleep(args.suivre)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrompu. Les éléments inventoriés sont conservés pour la reprise.")
    except (Problem, OSError, subprocess.SubprocessError, sqlite3.Error, ValueError, KeyError, BadZipFile) as exc:
        sys.exit(f"Erreur : {exc}")
