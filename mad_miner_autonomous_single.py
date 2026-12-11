#!/usr/bin/env python3
"""
MAD MINER AUTONOMOUS v3.1 — SINGLE-FILE EDITION
Includes Stratum V1 CPU reference miner, Serpent Hex validation, DELTA-66
research scoring, SHA-256 hash-chained audit, and autonomous supervisor.

Python 3.10+, standard library only.
Safety: DELTA-66 does not alter Bitcoin consensus, block headers, pool
difficulty, share targets, or nonce validity. CPU reference mining is not
ASIC software. Use only pools/accounts you are authorized to access.
Keep credentials in environment variables, never hard-code them.
"""
from __future__ import annotations
import argparse, hashlib, json, logging, math, os, queue, secrets, signal
import socket, ssl, statistics, struct, subprocess, sys, threading, time
import urllib.error, urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

'Append-only SHA-256 hash-chained audit log.'

def append_audit(path: str, event: dict) -> dict:
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    previous = '0' * 64
    if os.path.exists(path):
        with open(path, 'rb') as f:
            lines = [line for line in f if line.strip()]
        if lines:
            previous = json.loads(lines[-1])['record_hash']
    record = {'timestamp': datetime.now(timezone.utc).isoformat(), 'previous_hash': previous, 'event': event}
    canonical = json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False)
    record['record_hash'] = hashlib.sha256(canonical.encode()).hexdigest()
    with open(path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n')
    return record

'Serpent Hex data-quality gates for six-domain observations.'

DOMAINS = {'financial', 'network', 'economic', 'technological', 'environmental', 'information'}

DEFAULT_BOUNDS = {'btc_price_usd': (0, 10000000), 'hashrate_eh_s': (0, 10000000), 'difficulty': (0, 10 ** 30), 'mempool_tx_count': (0, 10 ** 10), 'cpi_index': (0, 10 ** 6), 'energy_twh': (0, 10 ** 8), 'developer_events': (0, 10 ** 12), 'information_volume': (0, 10 ** 15)}

def _parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp must include timezone')
    return dt.astimezone(timezone.utc)

def validate_observations(observations: list[dict[str, Any]], max_age_seconds=86400, bounds=None, now=None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    bounds = bounds or DEFAULT_BOUNDS
    results, seen, batch_reject = ([], set(), False)
    for item in observations:
        reasons = []
        domain = item.get('domain')
        metric = item.get('metric')
        if domain not in DOMAINS:
            reasons.append('unknown domain')
        key = (domain, metric)
        if key in seen:
            reasons.append('duplicate domain/metric')
            batch_reject = True
        seen.add(key)
        source = item.get('source')
        url = item.get('url', '')
        parsed = urlparse(url)
        if not source or parsed.scheme != 'https' or (not parsed.netloc):
            reasons.append('source must be named and URL must use HTTPS')
        try:
            value = float(item.get('value'))
            if not math.isfinite(value):
                raise ValueError()
        except (TypeError, ValueError):
            value = None
            reasons.append('value must be finite numeric')
        if not item.get('unit'):
            reasons.append('unit missing')
        try:
            observed = _parse_time(str(item.get('observed_at', '')))
            age = (now - observed).total_seconds()
            if age < -300:
                reasons.append('observation timestamp is in the future')
            elif age > max_age_seconds:
                reasons.append('observation is stale')
        except Exception:
            reasons.append('observed_at must be timezone-aware ISO-8601')
        if metric in bounds and value is not None:
            lo, hi = bounds[metric]
            if not lo <= value <= hi:
                reasons.append('value outside configured plausibility bounds')
        hard = any((x in reasons for x in ('unknown domain', 'duplicate domain/metric', 'source must be named and URL must use HTTPS', 'value must be finite numeric', 'unit missing', 'observation timestamp is in the future', 'observed_at must be timezone-aware ISO-8601')))
        verdict = 'REJECT' if hard else 'WARN' if reasons else 'PASS'
        results.append({'domain': domain, 'metric': metric, 'value': value, 'unit': item.get('unit'), 'source': source, 'url': url, 'verdict': verdict, 'reasons': reasons, 'observed_at': item.get('observed_at')})
    rejected = sum((r['verdict'] == 'REJECT' for r in results))
    return {'validator': 'Serpent Hex 1.0', 'eligible': rejected == 0 and (not batch_reject), 'counts': {v: sum((r['verdict'] == v for r in results)) for v in ('PASS', 'WARN', 'REJECT')}, 'results': results, 'missing_domains': sorted(DOMAINS - {r['domain'] for r in results if r['verdict'] != 'REJECT' and r['domain'] in DOMAINS})}

'DELTA-66 six-domain paper analytics. Never changes Bitcoin consensus or mining target.'

DELTA_DOMAINS = ('financial', 'network', 'economic', 'technological', 'environmental', 'information')

DEFAULT_WEIGHTS = {'financial': 0.25, 'network': 0.2, 'economic': 0.15, 'technological': 0.15, 'environmental': 0.1, 'information': 0.15}

def _median_mad(values: list[float]) -> tuple[float, float]:
    med = statistics.median(values)
    mad = statistics.median([abs(x - med) for x in values])
    return (med, mad)

def score_domains(records: list[dict[str, Any]], weights=None) -> dict[str, Any]:
    """Score each domain using robust median/MAD z-scores over its metric values.

    Input records must already have passed Serpent Hex. Metrics within a domain
    are combined as the mean of their clipped robust z-scores.
    """
    weights = weights or DEFAULT_WEIGHTS
    grouped: dict[str, list[float]] = {}
    for r in records:
        if r.get('verdict') not in ('PASS', 'WARN'):
            continue
        domain = r['domain']
        grouped.setdefault(domain, []).append(float(r['value']))
    domain_scores = {}
    active_weight = 0.0
    weighted = 0.0
    for domain in DELTA_DOMAINS:
        vals = grouped.get(domain, [])
        if not vals:
            continue
        med, mad = _median_mad(vals)
        scale = 1.4826 * mad
        z = 0.0 if scale < 1e-12 else max(-5.0, min(5.0, (vals[-1] - med) / scale))
        domain_scores[domain] = {'score': z, 'observations': len(vals), 'median': med, 'mad': mad}
        w = float(weights.get(domain, 0.0))
        if w > 0:
            weighted += w * z
            active_weight += w
    score = weighted / active_weight if active_weight else None
    return {'model': 'DELTA-66 robust median/MAD baseline', 'score': score, 'coverage': len(domain_scores) / len(DELTA_DOMAINS), 'active_domains': list(domain_scores), 'domains': domain_scores, 'interpretation': 'research signal only; not a price guarantee or mining-control input'}

"\nMAD Miner — Bitcoin Stratum V1 reference client\nPython 3.10+, standard library only.\n\nThis is an educational CPU reference miner. DELTA-66/Serpent Hex are separate monitoring tools.\nThis miner implements classic Stratum V1\nsubscribe/authorize/notify/set_difficulty/submit. It is not ASIC software and\nwill be extremely slow against the Bitcoin network.\n\nConfigure with environment variables:\n  MAD_POOL_HOST, MAD_POOL_PORT, MAD_WORKER, MAD_PASSWORD\n  MAD_TLS=1 for TLS, MAD_EXTRANONCE2_SIZE=4 (default)\n  MAD_RECONNECT_SECONDS=5, MAD_MAX_NONCE=4294967295\n\nImportant:\n- Use only a pool/account you are authorized to use.\n- Never put pool passwords in source code or share them in chat.\n- Stratum V1 implementations differ in prevhash byte ordering. This client\n  implements the common word-swapped prevhash convention. Verify with your\n  pool's documentation before using it for real work.\n- No Delta-66 score changes Bitcoin's consensus target or header format.\n"

DIFF1_TARGET = 26959535291011309493156476344723991336010898738574164086137773096960

LOG = logging.getLogger('mad_miner')

def sha256d(data: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(data).digest()).digest()

def reverse_words(data: bytes) -> bytes:
    if len(data) % 4:
        raise ValueError('word-swapped field length must be divisible by 4')
    return b''.join((data[i:i + 4][::-1] for i in range(0, len(data), 4)))

def compact_to_target(bits_hex: str) -> int:
    bits = int(bits_hex, 16)
    exponent = bits >> 24
    mantissa = bits & 8388607
    if bits & 8388608 or mantissa == 0 or exponent > 34:
        raise ValueError('invalid compact target')
    target = mantissa >> 8 * (3 - exponent) if exponent <= 3 else mantissa << 8 * (exponent - 3)
    if target <= 0 or target >= 1 << 256:
        raise ValueError('target out of range')
    return target

def varint(n: int) -> bytes:
    if n < 253:
        return bytes([n])
    if n <= 65535:
        return b'\xfd' + struct.pack('<H', n)
    if n <= 4294967295:
        return b'\xfe' + struct.pack('<I', n)
    return b'\xff' + struct.pack('<Q', n)

def coinbase_script(ex1: bytes, ex2: bytes, height: Optional[int]=None) -> bytes:
    return ex1 + ex2

def build_coinbase(coinb1: str, ex1: str, ex2: str, coinb2: str) -> bytes:
    return bytes.fromhex(coinb1 + ex1 + ex2 + coinb2)

def merkle_root(coinbase_hash: bytes, branches: list[str]) -> bytes:
    root = coinbase_hash
    for branch_hex in branches:
        branch = bytes.fromhex(branch_hex)
        if len(branch) != 32:
            raise ValueError('Merkle branch must be 32 bytes')
        root = sha256d(root + branch)
    return root

def make_header(version_hex: str, prevhash_hex: str, merkle: bytes, ntime_hex: str, nbits_hex: str, nonce: int) -> bytes:
    version = int(version_hex, 16)
    ntime = int(ntime_hex, 16)
    nbits = int(nbits_hex, 16)
    prevhash = reverse_words(bytes.fromhex(prevhash_hex))
    merkle_field = merkle[::-1]
    header = struct.pack('<I', version) + prevhash + merkle_field + struct.pack('<I', ntime) + struct.pack('<I', nbits) + struct.pack('<I', nonce)
    if len(header) != 80:
        raise AssertionError('Bitcoin block header must be 80 bytes')
    return header

@dataclass
class Job:
    job_id: str
    prevhash: str
    coinb1: str
    coinb2: str
    branches: list[str]
    version: str
    nbits: str
    ntime: str
    clean: bool

class StratumClient:

    def __init__(self, host: str, port: int, worker: str, password: str, use_tls: bool, ex2_size: int=4):
        self.host, self.port = (host, port)
        self.worker, self.password = (worker, password)
        self.use_tls = use_tls
        self.ex2_size = ex2_size
        self.sock: Optional[socket.socket] = None
        self.file = None
        self.next_id = 1
        self.pending: dict[int, dict[str, Any]] = {}
        self.ex1 = ''
        self.ex1_size = 0
        self.difficulty = 1.0
        self.job: Optional[Job] = None
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.accepted = 0
        self.rejected = 0
        self.hashes = 0
        self.started = time.time()

    def connect(self) -> None:
        raw = socket.create_connection((self.host, self.port), timeout=20)
        raw.settimeout(None)
        if self.use_tls:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        else:
            self.sock = raw
        self.file = self.sock.makefile('rwb', buffering=0)
        LOG.info('Connected to %s:%d (TLS=%s)', self.host, self.port, self.use_tls)
        self.send_request('mining.subscribe', ['MAD-Miner/1.0'], 'subscribe')
        self.send_request('mining.authorize', [self.worker, self.password], 'authorize')

    def close(self) -> None:
        try:
            if self.file:
                self.file.close()
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.file = None
        self.sock = None

    def send(self, obj: dict[str, Any]) -> None:
        if not self.file:
            raise ConnectionError('not connected')
        payload = json.dumps(obj, separators=(',', ':')).encode() + b'\n'
        self.file.write(payload)

    def send_request(self, method: str, params: list[Any], kind: str) -> int:
        req_id = self.next_id
        self.next_id += 1
        self.pending[req_id] = {'kind': kind, 'method': method}
        self.send({'id': req_id, 'method': method, 'params': params})
        return req_id

    def submit(self, job: Job, ex2: str, nonce: int) -> None:
        self.send_request('mining.submit', [self.worker, job.job_id, ex2, job.ntime, f'{nonce:08x}'], 'submit')

    def handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get('method')
        if method == 'mining.set_difficulty':
            self.difficulty = float(msg['params'][0])
            if self.difficulty <= 0:
                raise ValueError('pool sent non-positive share difficulty')
            LOG.info('Share difficulty set to %s', self.difficulty)
        elif method == 'mining.set_extranonce':
            self.ex1 = str(msg['params'][0])
            self.ex1_size = int(msg['params'][1])
            LOG.info('Extranonce updated')
        elif method == 'mining.notify':
            p = msg['params']
            if len(p) < 9:
                raise ValueError('malformed mining.notify')
            self.job = Job(job_id=str(p[0]), prevhash=str(p[1]), coinb1=str(p[2]), coinb2=str(p[3]), branches=list(p[4]), version=str(p[5]), nbits=str(p[6]), ntime=str(p[7]), clean=bool(p[8]))
            LOG.info('New job %s (clean=%s)', self.job.job_id, self.job.clean)
        elif msg.get('id') is not None:
            req_id = msg['id']
            pending = self.pending.pop(req_id, None)
            if pending:
                kind = pending['kind']
                if kind == 'subscribe':
                    result = msg.get('result')
                    if not result or len(result) < 3:
                        raise RuntimeError(f'subscribe failed: {msg}')
                    self.ex1 = str(result[1])
                    self.ex1_size = int(result[2])
                    LOG.info('Subscribed; extranonce1 size=%d', self.ex1_size)
                elif kind == 'authorize':
                    if msg.get('result') is not True:
                        raise RuntimeError(f'pool authorization failed: {msg}')
                    LOG.info('Worker authorized')
                elif kind == 'submit':
                    if msg.get('result') is True:
                        self.accepted += 1
                        LOG.info('Share accepted')
                    else:
                        self.rejected += 1
                        LOG.warning('Share rejected: %s', msg.get('error'))

    def read_loop(self) -> None:
        assert self.file
        while not self.stop_event.is_set():
            line = self.file.readline()
            if not line:
                raise ConnectionError('pool closed connection')
            try:
                msg = json.loads(line.decode('utf-8'))
                if isinstance(msg, dict):
                    self.handle_message(msg)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                LOG.warning('Ignoring malformed pool message: %s', exc)

    def mine_job(self, job: Job) -> None:
        if not self.ex1 and self.ex1_size == 0:
            LOG.warning('Waiting for subscribe response / extranonce')
            return
        ex2_bytes = secrets.token_bytes(self.ex2_size)
        ex2 = ex2_bytes.hex()
        coinbase = build_coinbase(job.coinb1, self.ex1, ex2, job.coinb2)
        root = merkle_root(sha256d(coinbase), job.branches)
        share_target = int(DIFF1_TARGET / self.difficulty)
        nonce = 0
        last_report = time.time()
        while nonce <= 4294967295 and (not self.stop_event.is_set()):
            with self.lock:
                if self.job is None or self.job.job_id != job.job_id:
                    return
            header = make_header(job.version, job.prevhash, root, job.ntime, job.nbits, nonce)
            digest = sha256d(header)
            value = int.from_bytes(digest, 'little')
            self.hashes += 1
            if value <= share_target:
                LOG.info('Found share candidate nonce=%08x hash=%s', nonce, digest[::-1].hex())
                self.submit(job, ex2, nonce)
                return
            nonce += 1
            if time.time() - last_report >= 10:
                elapsed = max(time.time() - self.started, 0.001)
                LOG.info('Hashes=%d rate=%.2f H/s accepted=%d rejected=%d', self.hashes, self.hashes / elapsed, self.accepted, self.rejected)
                last_report = time.time()
        if nonce > 4294967295:
            LOG.info('Nonce space exhausted; rotating extranonce')

    def run_connected(self) -> None:
        reader = threading.Thread(target=self.read_loop, daemon=True)
        reader.start()
        current_job = None
        while not self.stop_event.is_set():
            with self.lock:
                job = self.job
            if job and (current_job is None or job.job_id != current_job):
                current_job = job.job_id
                self.mine_job(job)
            elif job:
                self.mine_job(job)
            else:
                time.sleep(0.25)
            if not reader.is_alive():
                raise ConnectionError('Stratum reader stopped')
        reader.join(timeout=1)

    def run_forever(self, reconnect_seconds: float=5.0) -> None:
        while not self.stop_event.is_set():
            try:
                self.connect()
                self.run_connected()
            except KeyboardInterrupt:
                self.stop_event.set()
            except Exception as exc:
                LOG.exception('Connection/mining cycle failed: %s', exc)
            finally:
                self.close()
            if not self.stop_event.is_set():
                LOG.info('Reconnecting in %.1f seconds', reconnect_seconds)
                self.stop_event.wait(reconnect_seconds)

def stratum_main() -> int:
    logging.basicConfig(level=os.getenv('MAD_LOG_LEVEL', 'INFO').upper(), format='%(asctime)s %(levelname)s %(message)s')
    host = os.getenv('MAD_POOL_HOST', '')
    worker = os.getenv('MAD_WORKER', '')
    if not host or not worker:
        print('Set MAD_POOL_HOST, MAD_POOL_PORT, MAD_WORKER and MAD_PASSWORD.')
        print('Example: MAD_POOL_HOST=stratum.example.net MAD_POOL_PORT=3333')
        print('         MAD_WORKER=account.worker MAD_PASSWORD=x python mad_miner.py')
        return 2
    port = int(os.getenv('MAD_POOL_PORT', '3333'))
    password = os.getenv('MAD_PASSWORD', 'x')
    use_tls = os.getenv('MAD_TLS', '0').lower() in {'1', 'true', 'yes'}
    ex2_size = int(os.getenv('MAD_EXTRANONCE2_SIZE', '4'))
    reconnect = float(os.getenv('MAD_RECONNECT_SECONDS', '5'))
    client = StratumClient(host, port, worker, password, use_tls, ex2_size)
    try:
        client.run_forever(reconnect)
    except KeyboardInterrupt:
        client.stop_event.set()
    finally:
        client.close()
    return 0

'\nMAD Miner Autonomous Supervisor\n- Continuously polls configured HTTPS JSON sources for six DELTA-66 domains.\n- Applies Serpent Hex validation, calculates a research-only DELTA-66 score,\n  and appends hash-chained audit records.\n- Optionally supervises the Stratum V1 miner as a child process.\n- Restarts the miner process after unexpected exits with backoff.\n\nThis does NOT change Bitcoin consensus, mining targets, or pool share rules.\n'

LOG = logging.getLogger('mad_autonomous')

STOP = False

DEFAULT_CONFIG = {'poll_interval_seconds': 300, 'request_timeout_seconds': 20, 'max_observation_age_seconds': 86400, 'run_stratum_miner': True, 'miner_restart_seconds': 10, 'miner_max_restart_seconds': 300, 'audit_path': 'data/mad_audit.jsonl', 'status_path': 'data/mad_status.json', 'sources': [{'domain': 'financial', 'metric': 'btc_price_usd', 'unit': 'USD/BTC', 'url': 'https://api.coinbase.com/v2/prices/BTC-USD/spot', 'value_path': 'data.amount', 'source': 'Coinbase public spot API'}, {'domain': 'network', 'metric': 'block_height', 'unit': 'blocks', 'url': 'https://mempool.space/api/blocks/tip/height', 'value_path': '$text', 'source': 'mempool.space public API'}]}

def _get_path(obj: Any, path: str) -> Any:
    if path == '$text':
        return obj
    cur = obj
    for part in path.split('.'):
        if isinstance(cur, list):
            cur = cur[int(part)]
        else:
            cur = cur[part]
    return cur

def load_config(path: Path) -> dict:
    if not path.exists():
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding='utf-8')
        LOG.warning('Created %s. Add sources for the remaining domains.', path)
    config = json.loads(path.read_text(encoding='utf-8'))
    for key, default in DEFAULT_CONFIG.items():
        config.setdefault(key, default)
    return config

def fetch_observations(config: dict) -> tuple[list[dict], list[dict]]:
    now = datetime.now(timezone.utc).isoformat()
    observations, errors = ([], [])
    for source in config.get('sources', []):
        try:
            url = source['url']
            if not url.startswith('https://'):
                raise ValueError('only HTTPS source URLs are allowed')
            req = urllib.request.Request(url, headers={'User-Agent': 'MAD-Miner/3.0'})
            with urllib.request.urlopen(req, timeout=int(config['request_timeout_seconds'])) as resp:
                raw = resp.read(2000000)
                content_type = resp.headers.get('Content-Type', '')
            if 'json' in content_type.lower() or raw.lstrip().startswith((b'{', b'[')):
                parsed = json.loads(raw.decode('utf-8'))
                value = _get_path(parsed, source.get('value_path', 'value'))
            else:
                value = raw.decode('utf-8').strip()
                if source.get('value_path') != '$text':
                    raise ValueError('non-JSON source must use value_path=$text')
            observations.append({'domain': source['domain'], 'metric': source['metric'], 'value': float(value), 'unit': source['unit'], 'source': source['source'], 'url': url, 'observed_at': now})
        except Exception as exc:
            errors.append({'domain': source.get('domain'), 'url': source.get('url'), 'error': str(exc)})
            LOG.warning('Source fetch failed (%s): %s', source.get('domain'), exc)
    return (observations, errors)

def write_status(path: str, status: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + '.tmp')
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding='utf-8')
    tmp.replace(target)

def start_miner() -> subprocess.Popen | None:
    """Launch this same single-file program in embedded Stratum-worker mode."""
    host = os.getenv('MAD_POOL_HOST', '')
    worker = os.getenv('MAD_WORKER', '')
    if not host or not worker:
        LOG.warning('Stratum miner not started: set MAD_POOL_HOST and MAD_WORKER.')
        return None
    return subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), '--stratum-worker'],
        env=os.environ.copy()
    )

def stop_handler(signum, frame):
    global STOP
    STOP = True
    LOG.info('Shutdown requested')

COMMANDS = {'help': 'show available commands', 'status': 'show miner and monitoring status', 'pause': 'pause mining (DELTA-66 monitoring continues)', 'resume': 'resume/restart mining', 'cycle': 'run an immediate data-ingestion and scoring cycle', 'reload': 'reload mad_autonomous.json configuration', 'quit': 'stop MAD Miner cleanly', 'exit': 'same as quit'}

def parse_command(line: str) -> str:
    """Normalize a prompt command; arguments are intentionally not accepted."""
    return line.strip().lower().split(maxsplit=1)[0] if line.strip() else ''

def prompt_reader(command_queue: 'queue.Queue[str]') -> None:
    print("\\nMAD Miner command prompt ready. Type 'help' for commands.", flush=True)
    while True:
        try:
            line = input('MAD> ')
        except (EOFError, KeyboardInterrupt):
            command_queue.put('quit')
            return
        command_queue.put(line)

def stop_child(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

def supervisor_main() -> int:
    global STOP
    parser = argparse.ArgumentParser(description='MAD Miner autonomous supervisor')
    parser.add_argument('--config', default='mad_autonomous.json')
    parser.add_argument('--once', action='store_true', help='run one data cycle, do not start miner')
    parser.add_argument('--no-miner', action='store_true', help='monitor only')
    parser.add_argument('--no-prompt', action='store_true', help='disable interactive command prompt')
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv('MAD_LOG_LEVEL', 'INFO').upper(), format='%(asctime)s %(levelname)s %(message)s')
    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)
    config = load_config(Path(args.config))
    miner = None
    restart_delay = max(1, int(config['miner_restart_seconds']))
    max_restart = max(restart_delay, int(config['miner_max_restart_seconds']))
    next_restart = 0.0
    mining_enabled = not args.no_miner and bool(config.get('run_stratum_miner', True))
    if not args.once and mining_enabled:
        miner = start_miner()
    command_queue: 'queue.Queue[str]' = queue.Queue()
    interactive = not args.once and (not args.no_prompt) and sys.stdin.isatty()
    if interactive:
        threading.Thread(target=prompt_reader, args=(command_queue,), daemon=True).start()
    cycle = 0
    force_cycle = True
    last_status = {}
    while not STOP:
        while True:
            try:
                raw_command = command_queue.get_nowait()
            except queue.Empty:
                break
            command = parse_command(raw_command)
            if command in ('',):
                continue
            if command in ('help', '?'):
                print('\\n'.join((f'  {name:<8} {desc}' for name, desc in COMMANDS.items())), flush=True)
            elif command == 'status':
                print(json.dumps({'mining_enabled': mining_enabled, 'miner_running': bool(miner and miner.poll() is None), 'cycle': cycle, 'last_status': last_status}, indent=2), flush=True)
            elif command == 'pause':
                mining_enabled = False
                stop_child(miner)
                miner = None
                print('Mining paused. Monitoring continues.', flush=True)
            elif command == 'resume':
                mining_enabled = True
                next_restart = 0.0
                print('Mining resumed; supervisor will start the Stratum worker.', flush=True)
            elif command == 'cycle':
                force_cycle = True
                print('Immediate data cycle queued.', flush=True)
            elif command == 'reload':
                config = load_config(Path(args.config))
                print('Configuration reloaded.', flush=True)
            elif command in ('quit', 'exit'):
                STOP = True
                print('Stopping MAD Miner...', flush=True)
                break
            else:
                print(f"Unknown command: {command}. Type 'help'.", flush=True)
        if STOP:
            break
        cycle += 1
        started = time.time()
        observations, fetch_errors = fetch_observations(config)
        validation = validate_observations(observations, max_age_seconds=int(config['max_observation_age_seconds']))
        accepted = [r for r in validation['results'] if r['verdict'] in ('PASS', 'WARN')]
        delta = score_domains(accepted)
        event = {'type': 'MAD_AUTONOMOUS_CYCLE', 'cycle': cycle, 'fetch_errors': fetch_errors, 'validation': validation, 'delta66': delta, 'miner': {'running': bool(miner and miner.poll() is None)}}
        audit_record = append_audit(config['audit_path'], event)
        status = {'timestamp': datetime.now(timezone.utc).isoformat(), 'cycle': cycle, 'fetch_errors': fetch_errors, 'validation': validation, 'delta66': delta, 'audit_hash': audit_record['record_hash'], 'miner_running': bool(miner and miner.poll() is None)}
        write_status(config['status_path'], status)
        last_status = status
        LOG.info('Cycle %d: %d/%d domains, Delta-66=%s, audit=%s', cycle, len(validation['results']), 6, delta.get('score'), audit_record['record_hash'][:12])
        if args.once:
            break
        if mining_enabled:
            if miner is None or miner.poll() is not None:
                now = time.time()
                if now >= next_restart:
                    if miner is not None:
                        LOG.warning('Miner exited (code %s); restarting', miner.returncode)
                    try:
                        miner = start_miner()
                    except Exception:
                        LOG.exception('Could not start miner')
                        miner = None
                    next_restart = now + restart_delay
                    restart_delay = min(max_restart, restart_delay * 2)
        interval = max(15, int(config['poll_interval_seconds']))
        remaining = max(1, interval - (time.time() - started))
        force_cycle = False
        for _ in range(int(remaining)):
            if STOP or force_cycle:
                break
            try:
                raw_command = command_queue.get(timeout=1) if interactive else None
            except queue.Empty:
                raw_command = None
            if raw_command is not None:
                command = parse_command(raw_command)
                if command in ('help', '?'):
                    print('\\n'.join((f'  {name:<8} {desc}' for name, desc in COMMANDS.items())), flush=True)
                elif command == 'status':
                    print(json.dumps({'mining_enabled': mining_enabled, 'miner_running': bool(miner and miner.poll() is None), 'cycle': cycle, 'last_status': last_status}, indent=2), flush=True)
                elif command == 'pause':
                    mining_enabled = False
                    stop_child(miner)
                    miner = None
                    print('Mining paused. Monitoring continues.', flush=True)
                elif command == 'resume':
                    mining_enabled = True
                    next_restart = 0.0
                    print('Mining resumed.', flush=True)
                elif command == 'cycle':
                    force_cycle = True
                    print('Running requested cycle now.', flush=True)
                    break
                elif command == 'reload':
                    config = load_config(Path(args.config))
                    print('Configuration reloaded.', flush=True)
                elif command in ('quit', 'exit'):
                    STOP = True
                    print('Stopping MAD Miner...', flush=True)
                    break
                elif command:
                    print(f"Unknown command: {command}. Type 'help'.", flush=True)
            elif not interactive:
                time.sleep(1)
    if miner and miner.poll() is None:
        LOG.info('Stopping Stratum miner')
        stop_child(miner)
    LOG.info('MAD Autonomous Supervisor stopped')
    return 0
def main() -> int:
    if "--stratum-worker" in sys.argv[1:]:
        return stratum_main()
    return supervisor_main()

if __name__ == "__main__":
    raise SystemExit(main())
