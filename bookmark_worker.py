"""Hourly owner-authorized bookmark worker; Jesse receives data, never X credentials."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path('/data/.hermes/workspace/wiki')
LIVE = Path('/data/.hermes/scripts')
STATE = Path('/data/.hermes/state/x-bookmark-review')
INTERVAL = 3600
DELTA_STATE = Path('/data/.hermes/state/delta-one-x')
DELTA_INTERVAL = 900
DELTA_COUNT = 50
# Fixed, owner-named profiles. Each snapshot is read by a signed wiki script.
PROFILES = {'nic_carter': Path('/data/.hermes/state/nic-carter-x'),
            'tulipking': Path('/data/.hermes/state/tulipking-x')}
PROFILE_INTERVAL = 1800
PROFILE_COUNT = 60
GENERATED_STATE_RULES = {
    'wiki/investing/assets/gocollect-watch/state.json':
        ('last_attempt_utc', 'last_good_utc'),
}


def atomic(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n')
    temp.chmod(0o600)
    temp.replace(path)


def load(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def bird_env(environ):
    allowed = ('PATH', 'HOME', 'LANG', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
    result = {k: environ[k] for k in allowed if k in environ}
    for source, target in [('X_BIRD_AUTH_TOKEN', 'AUTH_TOKEN'), ('X_BIRD_CT0', 'CT0')]:
        if not environ.get(source):
            raise ValueError('Bookmark session is unavailable')
        result[target] = environ[source]
    return result


def collect_bird(environ=None):
    """Read the fixed 100-bookmark window; reject incomplete/malformed output."""
    result = subprocess.run(['bird', 'bookmarks', '--count', '100', '--json', '--plain'],
                            env=bird_env(os.environ if environ is None else environ),
                            capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError('Bookmark read failed')
    try:
        posts = json.loads(result.stdout)
    except (UnicodeError, ValueError):
        raise ValueError('Invalid bookmark response') from None
    if not isinstance(posts, list) or not 1 <= len(posts) <= 100:
        raise ValueError('Invalid bookmark response')
    ids = set()
    for post in posts:
        if (not isinstance(post, dict)
                or not isinstance(post.get('id'), str)
                or not re.fullmatch(r'[0-9]+', post['id'])
                or not isinstance(post.get('text'), str)
                or not isinstance(post.get('author'), dict)
                or not isinstance(post['author'].get('username'), str)
                or not post['author']['username']
                or post['id'] in ids):
            raise ValueError('Invalid bookmark response')
        ids.add(post['id'])
    return posts

def collect_delta_tweets(environ=None):
    """Read a bounded, recent profile window; never pass the cookie env to Jesse."""
    result = subprocess.run(
        ['bird', 'user-tweets', '@DeltaOne', '-n', str(DELTA_COUNT), '--json', '--plain'],
        env=bird_env(os.environ if environ is None else environ),
        capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError('DeltaOne read failed')
    try:
        response = json.loads(result.stdout)
    except (UnicodeError, ValueError):
        raise ValueError('Invalid DeltaOne response') from None
    # Bird 0.8.0 wraps user-tweets JSON when -n exceeds 20.
    if not isinstance(response, dict) or not isinstance(response.get('tweets'), list):
        raise ValueError('Invalid DeltaOne response')
    tweets = response['tweets']
    if not 1 <= len(tweets) <= DELTA_COUNT:
        raise ValueError('Invalid DeltaOne response')
    ids = set()
    for tweet in tweets:
        if (not isinstance(tweet, dict)
                or not isinstance(tweet.get('id'), str)
                or not re.fullmatch(r'[0-9]+', tweet['id'])
                or tweet['id'] in ids
                or not isinstance(tweet.get('text'), str)
                or not isinstance(tweet.get('author'), dict)
                or not isinstance(tweet['author'].get('username'), str)
                or not tweet['author']['username']):
            raise ValueError('Invalid DeltaOne response')
        ids.add(tweet['id'])
    if not any(t['author']['username'].casefold() == 'deltaone' for t in tweets):
        raise ValueError('Invalid DeltaOne response')
    return tweets


def delta_event_tweets(tweets):
    """Only the Jensen Huang board clearing/restoration story, not a profile feed."""
    matches = []
    for tweet in tweets:
        if tweet['author']['username'].casefold() != 'deltaone':
            continue  # A profile timeline may contain someone else's repost.
        text = tweet['text'].casefold()
        if (re.search(r'\b(?:jensen|huang)\b', text)
                and re.search(r'\b(?:nvidia|nvda|board|ceo)\b', text)
                and re.search(r'\b(?:clear(?:ed|ing|ance)?|exonerat(?:e|ed|ion)|'
                              r'restor(?:e|ed|ation)|reinstat(?:e|ed|ement)|'
                              r'reappoint(?:ed|ment)|return(?:ed|s|ing)?|'
                              r'resume(?:d|s)?|back)\b', text)):
            matches.append({'id': tweet['id'], 'text': tweet['text'],
                            'author': 'DeltaOne',
                            'url': f"https://x.com/DeltaOne/status/{tweet['id']}"})
    return matches


def private_atomic(path, value):
    """Atomic replacement in a private directory; no predictable temporary name."""
    directory = path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError('DeltaOne state directory is not private')
    directory.chmod(0o700)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=directory, prefix='.snapshot-',
                                         delete=False, encoding='utf-8') as out:
            name = out.name
            os.fchmod(out.fileno(), 0o600)
            json.dump(value, out, indent=2)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def delta_cycle(state_dir=DELTA_STATE, clock=time.time):
    """Independent deadline and failure surface; no bookmark sync/cron side effects."""
    started = clock()
    status_path = state_dir / 'worker-status.json'
    state = {'status': 'running', 'started_at': started,
             'next_run_at': started + DELTA_INTERVAL, 'interval_seconds': DELTA_INTERVAL}
    private_atomic(status_path, state)
    snapshot: dict[str, object] = {'collected_at_utc': datetime.now(timezone.utc).isoformat(),
                'status': 'failed', 'source': '@DeltaOne',
                'topic': 'Jensen Huang board clearing/restoration'}
    try:
        tweets = collect_delta_tweets()
        snapshot.update(status='ok', posts=delta_event_tweets(tweets))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        # Never record stderr, response fragments, exception text, or cookie values.
        snapshot['reason'] = 'DeltaOne collection unavailable; inspect Bird session'
    private_atomic(state_dir / 'snapshot.json', snapshot)
    state.update(status='waiting', collection_status=snapshot['status'],
                 completed_at=clock())
    private_atomic(status_path, state)
    return state


def collect_profile_posts(handle, environ=None):
    """Bounded read of one fixed profile; Jesse receives post text, never X credentials."""
    result = subprocess.run(
        ['bird', 'user-tweets', '@' + handle, '-n', str(PROFILE_COUNT), '--json', '--plain'],
        env=bird_env(os.environ if environ is None else environ),
        capture_output=True, timeout=90)
    if result.returncode:
        raise ValueError('Profile read failed')
    try:
        tweets = json.loads(result.stdout)['tweets']
        posts = [{'id': t['id'], 'author': handle, 'text': t['text'],
                  'is_reply': bool(t.get('inReplyToStatusId'))}
                 for t in tweets
                 if t['author']['username'].casefold() == handle]
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError('Invalid profile response') from None
    if (not posts or len(posts) > PROFILE_COUNT
            or len({p['id'] for p in posts}) != len(posts)
            or not all(isinstance(p['id'], str) and re.fullmatch(r'[0-9]+', p['id'])
                       and isinstance(p['text'], str) for p in posts)):
        raise ValueError('Invalid profile response')
    return posts


def profile_cycle(handle, state_dir, clock=time.time):
    """Write one profile's snapshot; skip until due."""
    started = clock()
    status_path = state_dir / 'worker-status.json'
    if started < load(status_path, {}).get('next_run_at', 0):
        return None
    snapshot: dict[str, object] = {'collected_at': started, 'status': 'failed',
                                   'source': '@' + handle}
    try:
        snapshot.update(status='ok', posts=collect_profile_posts(handle))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        snapshot['reason'] = 'Profile collection unavailable; inspect Bird session'
    private_atomic(state_dir / 'snapshot.json', snapshot)
    private_atomic(status_path, {'next_run_at': started + PROFILE_INTERVAL,
                                 'collection_status': snapshot['status']})
    return snapshot


def delta_main():
    DELTA_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if DELTA_STATE.is_symlink():
        raise ValueError('DeltaOne state directory is not private')
    DELTA_STATE.chmod(0o700)
    lock_path = DELTA_STATE / 'worker.lock'
    with lock_path.open('a') as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        while True:
            try:
                previous = load(DELTA_STATE / 'worker-status.json', {})
                if time.time() >= previous.get('next_run_at', 0):
                    delta_cycle()
            except (OSError, ValueError, TypeError):
                # No exception text from Bird or the filesystem reaches logs.
                print('{"worker":"delta-one","status":"failed"}', flush=True)
            for handle, state_dir in PROFILES.items():
                try:
                    profile_cycle(handle, state_dir)
                except (OSError, ValueError, TypeError):
                    print(json.dumps({'worker': handle, 'status': 'failed'}), flush=True)
            time.sleep(15)


def jesse_env(environ):
    return {k: v for k, v in environ.items()
            if k not in ('AUTH_TOKEN', 'CT0', 'X_BOOKMARK_OAUTH_BOOTSTRAP')
            and not k.startswith(('X_BIRD_', 'X_OAUTH_'))}


def _git(root, *args):
    return subprocess.run(['git', *args], cwd=root, env=jesse_env(os.environ), capture_output=True, timeout=30)


def _json_candidate(payload, timestamp_fields):
    try:
        value = json.loads(payload)
        if not isinstance(value, dict) or not isinstance(value.get('latest'), dict):
            return None
        stamp = next((value.get(field) for field in timestamp_fields if value.get(field)), None)
        if not isinstance(stamp, str):
            return None
        freshness = datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
        return freshness, value
    except (json.JSONDecodeError, TypeError, ValueError):
        return None


def repair_generated_state_conflicts(root=ROOT):
    """Resolve only timestamped generated-state conflicts; fail closed otherwise."""
    result = _git(root, 'diff', '--name-only', '--diff-filter=U', '-z')
    if result.returncode:
        raise ValueError('Unable to inspect repository conflicts')
    conflicts = [p.decode() for p in result.stdout.split(b'\0') if p]
    if not conflicts:
        return []
    unknown = sorted(set(conflicts) - set(GENERATED_STATE_RULES))
    if unknown:
        raise ValueError('Repository conflict requires manual review: ' + ', '.join(unknown))

    repaired = []
    for relative in conflicts:
        fields = GENERATED_STATE_RULES[relative]
        candidates = []
        # During an autostash conflict, stage 2 is updated upstream and stage 3
        # is the preserved local state. Freshness wins; ties preserve local.
        for stage, priority in ((1, 0), (2, 1), (3, 3)):
            shown = _git(root, 'show', f':{stage}:{relative}')
            if shown.returncode == 0:
                parsed = _json_candidate(shown.stdout.decode(), fields)
                if parsed:
                    candidates.append((parsed[0], priority, parsed[1]))
        path = root / relative
        if path.exists():
            parsed = _json_candidate(path.read_text(), fields)
            if parsed:
                candidates.append((parsed[0], 2, parsed[1]))
        if not candidates:
            raise ValueError('Generated-state conflict has no valid snapshot: ' + relative)
        _, _, winner = max(candidates, key=lambda row: (row[0], row[1]))
        temp = path.with_suffix(path.suffix + '.repair')
        temp.write_text(json.dumps(winner, indent=2) + '\n')
        temp.replace(path)
        added = _git(root, 'add', '--', relative)
        if added.returncode:
            raise ValueError('Unable to stage generated-state repair: ' + relative)
        # Clear the unmerged index without staging generated runtime state for an
        # unrelated future commit. A newer local snapshot remains as a worktree
        # modification; an upstream winner becomes clean.
        unstaged = _git(root, 'reset', '-q', 'HEAD', '--', relative)
        if unstaged.returncode:
            raise ValueError('Unable to unstage generated-state repair: ' + relative)
        repaired.append(relative)

    remaining = _git(root, 'diff', '--name-only', '--diff-filter=U')
    if remaining.returncode or remaining.stdout.strip():
        raise ValueError('Repository still has unresolved conflicts after maintenance')
    return repaired


def sync_repository(root=ROOT, live=LIVE, environ=None):
    """Run signed wiki sync, auto-healing the narrow generated-state allowlist."""
    env = jesse_env(environ or os.environ)
    command = ['bash', str(live / 'wiki_git_pull.sh')]
    sync = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=120)
    if sync.returncode == 0:
        return sync
    if not repair_generated_state_conflicts(root):
        return sync
    retry = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=120)
    return retry


def verify_runtime():
    result = subprocess.run([sys.executable, str(LIVE / 'manifest_tool.py'),
        'verify', '--dir', str(ROOT / 'agent/scripts')], env=jesse_env(os.environ), capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError('Signed runtime verification failed')
    approved = set(result.stdout.decode().splitlines())
    for name in ('x_bookmark_watch.py', 'repo_paths.py'):
        source, deployed = ROOT / 'agent/scripts' / name, LIVE / name
        if name not in approved or deployed.is_symlink():
            raise ValueError('Unapproved bookmark runtime')
        if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(deployed.read_bytes()).digest():
            raise ValueError('Bookmark runtime hash mismatch')


def job_state(job_id):
    data = load(Path('/data/.hermes/cron/jobs.json'), {})
    rows = data if isinstance(data, list) else data.get('jobs', [])
    match = [j for j in rows if j.get('id') == job_id]
    if len(match) != 1 or match[0].get('name') != 'hourly-x-bookmark-research':
        raise ValueError('Bookmark review job is missing')
    if not match[0].get('enabled'):
        raise ValueError('Bookmark research schedule is paused')
    return match[0]


def delivery_confirmed(job_id, since):
    with sqlite3.connect('file:/data/.hermes/cron/executions.db?mode=ro', uri=True) as db:
        rows = db.execute('SELECT status, delivery_outcome, started_at FROM executions WHERE job_id=? ORDER BY claimed_at DESC LIMIT 3', (job_id,)).fetchall()
    return any(status == 'completed' and outcome == 'delivered' and at and
               datetime.fromisoformat(at).timestamp() >= since - 5
               for status, outcome, at in rows)


def acknowledge(job_id, started, state_dir=STATE):
    job = job_state(job_id)
    at = datetime.fromisoformat(job.get('last_run_at') or '1970-01-01T00:00:00+00:00').timestamp()
    if at < started - 5 or job.get('last_status') != 'ok' or job.get('last_delivery_error'):
        raise ValueError('Jesse completion or Telegram delivery is unconfirmed')
    gate = load(state_dir / 'gate.json', {})
    if at < gate.get('gate_run_at', float('inf')) - 5:
        raise ValueError('Current review has not completed')
    if gate.get('wakeAgent') and not delivery_confirmed(job_id, gate['gate_run_at']):
        raise ValueError('Telegram delivery receipt is missing; retain report')
    done = load(state_dir / 'delivered.json', {'receipts': [], 'activated': False})
    targets = list(gate.get('deliver_receipts', []))
    if gate.get('batch'):
        targets.append(Path(gate['batch']).stem)
    if gate.get('status') == 'awaiting_publish':
        targets.extend(Path(p).stem for p in gate.get('receipts', []))
    for batch_id in targets:
        path = ROOT / 'projects/x-bookmark-review/completed' / (batch_id + '.json')
        if not path.exists():
            raise ValueError('Review did not finish its batch; keep pending')
        result = subprocess.run(['git', 'show', 'origin/main:' + path.relative_to(ROOT).as_posix()],
            cwd=ROOT, env=jesse_env(os.environ), capture_output=True, timeout=20)
        if result.returncode or result.stdout != path.read_bytes():
            raise ValueError('Completion receipt is not published; keep pending')
    done['receipts'] = sorted(set(done['receipts']) | set(targets))
    if gate.get('status') == 'activation':
        done['activated'] = True
    if gate.get('status') == 'blocked' and gate.get('wakeAgent'):
        gate['failure_notified'] = gate['reason']
        atomic(state_dir / 'gate.json', gate)
    done['last_success_at'] = time.time()
    done['last_ack_job_at'] = job['last_run_at']
    atomic(state_dir / 'delivered.json', done)
    return gate.get('status', 'unknown')


def cycle(state, status_path, job_id, clock=time.time):
    started = clock()
    state.update(status='running', started_at=started, next_run_at=started + INTERVAL)
    atomic(status_path, state)
    try:
        sync = sync_repository()
        verify_runtime()
        snapshot = {'collected_at_utc': datetime.now(timezone.utc).isoformat(),
                    'sync_ok': sync.returncode == 0, 'status': 'failed'}
        try:
            posts = collect_bird()
            snapshot.update(status='ok', posts=posts)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            # Never save/log raw stderr, response fragments or credentials.
            snapshot['status'] = 'failed'
            snapshot['reason'] = 'Bookmark collection unavailable; inspect Bird session'
        atomic(status_path.parent / 'snapshot.json', snapshot)
        state.update(status='waiting',
                     collection_status=snapshot['status'], sync_ok=snapshot['sync_ok'])
        state.pop('error', None)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        state.update(status='failed', error=str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    state['completed_at'] = clock()
    atomic(status_path, state)
    print(json.dumps({'worker': 'bookmarks', 'status': state['status'],
                      'next_run_at': state['next_run_at']}), flush=True)


def main():
    job_id = os.environ.get('X_BOOKMARK_REVIEW_JOB_ID', '')
    if not re.fullmatch(r'[a-f0-9]{12}', job_id):
        raise ValueError('Set the existing bookmark review job ID')
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / 'worker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        path = STATE / 'worker-status.json'
        state = load(path, {})
        state.update(pid=os.getpid(), worker_started_at=time.time(), interval_seconds=INTERVAL)
        while True:
            if time.time() >= state.get('next_run_at', 0):
                cycle(state, path, job_id)
            # Observe scheduler completion without dispatching or waking a model.
            # Collection and research each have one owner; the cron stays hourly.
            try:
                job = job_state(job_id)
                done = load(STATE / 'delivered.json', {})
                if job.get('last_run_at') and job.get('last_run_at') != done.get('last_ack_job_at') and not job.get('fire_claim'):
                    gate = load(STATE / 'gate.json', {})
                    acknowledge(job_id, gate.get('gate_run_at', float('inf')))
                    state.pop('review_error', None)
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                state['review_error'] = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            state['heartbeat_at'] = time.time()
            atomic(path, state)
            time.sleep(15)


if __name__ == '__main__':
    if sys.argv[1:] == ['--delta']:
        delta_main()
    elif len(sys.argv) == 1:
        main()
    else:
        raise ValueError('Unknown worker mode')
