"""mobilize: every test runs in a fake home folder with a throwaway gittw "remote" (a bare repo
on disk), so nothing touches ~/.task, ~/.ssh, ~/.bashrc or the network. The data URL is a
plain path, so the SSH key and access steps are skipped; Termux is never detected."""
import hashlib
import importlib.util
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import shutil
from types import SimpleNamespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("mobilize", ROOT / "mobilize.py")
mobilize = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mobilize)

SEED = {
    '.taskrc': 'data.location=~/.task\nhooks=off\ninclude ~/.task/config/included.rc\n'
               '\n# This station only\ninclude ~/.task/local.rc\n',
    'config/included.rc': 'include ~/.task/config/nag-state.rc\ninclude ~/.task/config/events.rc\n',
    'config/events.rc': 'include holidays.rc\n',
    'config/holidays.rc': 'holiday.x.name=X\nholiday.x.date=20260101\n',
    '.gitignore': 'local.rc\nconfig/nag-state.rc\n',
    'pending.data': '',
    'scripts/tw': '#!/bin/sh\necho tw\n',
}


def sh(*argv, cwd=None):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / 'home'
    h.mkdir()
    monkeypatch.setenv('HOME', str(h))
    for var in ('TW_TASK_DIR', 'TASKRC', 'TASKDATA', 'TERMUX_VERSION', 'PREFIX'):
        monkeypatch.delenv(var, raising=False)
    for k, v in (('GIT_AUTHOR_NAME', 't'), ('GIT_AUTHOR_EMAIL', 't@t'),
                 ('GIT_COMMITTER_NAME', 't'), ('GIT_COMMITTER_EMAIL', 't@t'),
                 ('GIT_CONFIG_GLOBAL', '/dev/null')):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(mobilize.urllib.request, 'urlopen',
                        lambda *a, **k: pytest.fail('a test reached the network'))
    return h


@pytest.fixture
def remote(tmp_path):
    """A bare repo holding a small gittw ~/.task; returns its path (the --data URL)."""
    def make(files=SEED):
        seed = tmp_path / 'seed'
        for rel, text in files.items():
            p = seed / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        (seed / 'scripts' / 'tw').chmod(0o755)
        sh('git', 'init', '-q', '-b', 'master', cwd=seed)
        sh('git', 'add', '-A', cwd=seed)
        sh('git', 'commit', '-qm', 'seed', cwd=seed)
        bare = tmp_path / 'remote.git'
        sh('git', 'clone', '-q', '--bare', str(seed), str(bare))
        return str(bare)
    return make


def init(*args):
    return mobilize.main(['init', '--station', 't1', '--platform', 'desktop', '--no-web', *args])


def test_init_sets_up_a_new_station(home, remote, capsys):
    url = remote()
    code = init('--data', url)
    out = capsys.readouterr().out
    t = home / '.task'
    assert (t / '.git').exists()
    assert (home / '.taskrc').is_symlink() and os.readlink(home / '.taskrc') == '.task/.taskrc'
    assert mobilize.read_rc(t / 'local.rc')['gittw.device'] == 't1'
    assert (t / 'config' / 'nag-state.rc').exists(), 'a gitignored include target is created empty'
    assert '.task/scripts' in (home / '.bashrc').read_text()
    rc = mobilize.read_rc(t / 'config' / 'mobilize.rc')
    assert rc['mobilize.data.push'] == url
    assert mobilize.stations(rc) == {'t1': {'platform': 'desktop'}}
    assert 'include ~/.task/config/mobilize.rc' in (t / 'config' / 'included.rc').read_text()
    assert ' fail ' not in out
    assert code in (0, 1), out          # 1: PATH isn't set in this process yet


def test_task_reads_the_new_station(home, remote):
    init('--data', remote())
    r = subprocess.run(['task', 'rc.hooks=off', '_get', 'rc.gittw.device', 'rc.tw.platforms'],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ['t1', 'desktop']


def test_init_commits_the_shared_files_together_and_does_not_push(home, remote):
    url = remote()
    init('--data', url)
    t = home / '.task'
    shown = sh('git', '-C', str(t), 'show', '--stat', '--format=%s', 'HEAD')
    assert shown.startswith('mobilize init: station t1 (desktop)')
    assert 'config/mobilize.rc' in shown and 'config/included.rc' in shown
    assert 'local.rc' not in shown.split('\n', 1)[1].replace('mobilize.rc', '')
    assert sh('git', '-C', str(t), 'status', '--porcelain', '--', 'config') == ''
    assert sh('git', '-C', str(t), 'rev-list', '--count', '@{u}..HEAD').strip() == '1'


def test_init_again_changes_nothing(home, remote, capsys):
    init('--data', remote())
    capsys.readouterr()
    before = {p: p.read_bytes() for p in home.rglob('*') if p.is_file() and '.git' not in p.parts}
    init()
    out = capsys.readouterr().out
    assert ' done ' not in out, out
    after = {p: p.read_bytes() for p in home.rglob('*') if p.is_file() and '.git' not in p.parts}
    assert before == after


def test_dry_run_changes_nothing(home, remote, capsys):
    code = init('--data', remote(), '--dry-run')
    out = capsys.readouterr().out
    assert code == 0
    assert ' would ' in out
    assert list(home.iterdir()) == []


def test_things_in_the_way_are_moved_aside_never_deleted(home, remote, capsys):
    (home / '.taskrc').write_text('old=1\n')
    (home / '.task').mkdir()
    (home / '.task' / 'stray').write_text('keep me')
    init('--data', remote())
    old_rc = list(home.glob('.taskrc.pre-mobilize-*'))
    old_dir = list(home.glob('.task.pre-mobilize-*'))
    assert len(old_rc) == 1 and old_rc[0].read_text() == 'old=1\n'
    assert len(old_dir) == 1 and (old_dir[0] / 'stray').read_text() == 'keep me'


def test_an_empty_task_dir_is_simply_replaced(home, remote):
    (home / '.task').mkdir()
    init('--data', remote())
    assert (home / '.task' / '.git').exists()
    assert not list(home.glob('.task.pre-mobilize-*'))


def test_a_missing_tracked_include_stops_init(home, remote, capsys):
    files = dict(SEED)
    files['config/included.rc'] += 'include ~/.task/config/gone.rc\n'
    code = init('--data', remote(files))
    out = capsys.readouterr().out
    assert code == 2
    assert 'gone.rc, which is missing and tracked' in out
    assert not (home / '.task' / 'config' / 'gone.rc').exists()


def test_no_data_url_and_no_clone_says_what_to_give(home, capsys):
    code = init()
    assert code == 2
    assert '--data' in capsys.readouterr().out


class _Download(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_installer(monkeypatch, body):
    """taskwarrior-2.6's install.sh, as downloaded: a script with this body; returns the URLs asked for."""
    asked = []
    def urlopen(url, timeout=None):
        asked.append(url)
        return _Download(body.encode())
    monkeypatch.setattr(mobilize.urllib.request, 'urlopen', urlopen)
    return asked


def test_taskwarrior_3_gets_a_loud_warning_but_init_carries_on(home, remote, monkeypatch, capsys):
    monkeypatch.setattr(mobilize, 'task_version', lambda: '3.1.0')
    asked = fake_installer(monkeypatch, 'echo "Replace Taskwarrior 3.1.0? (no)"; exit 1\n')   # the owner said no
    code = init('--data', remote())
    out = capsys.readouterr().out
    assert '!!! WARNING: Taskwarrior 3.1.0 is installed' in out
    assert (home / '.task' / '.git').exists(), 'not blocked'
    assert 'NOT 2.6 or a later 2.x' in out, 'check says so too'
    assert code == 1
    assert asked == [mobilize.TASK_INSTALLER]


def _task_init(notes):
    init = mobilize.Init.__new__(mobilize.Init)
    init.dry, init.out = False, lambda *a: None
    init.note = lambda status, step, detail: notes.append((status, detail))
    init.act = lambda step, detail, fn: (fn(), True)[1]
    return init


def test_step_task_runs_the_synced_installer_before_downloading(home, monkeypatch):
    script = home / '.task' / 'scripts' / 'taskwarrior-2.6'
    script.parent.mkdir(parents=True)
    flag = home / 'installed'
    script.write_text(f'touch {flag}\n')
    monkeypatch.setattr(mobilize, 'task_version', lambda: '2.6.2' if flag.exists() else None)
    assert _task_init([]).step_task()               # the home fixture fails any download
    assert flag.exists()


def test_step_task_stops_init_when_nothing_got_installed(home, monkeypatch):
    monkeypatch.setattr(mobilize, 'task_version', lambda: None)
    fake_installer(monkeypatch, 'echo "building 2.6.2 needs: cmake"; exit 1\n')
    with pytest.raises(SystemExit, match='Taskwarrior 2.6.2 is not installed'):
        _task_init([]).step_task()


def test_edit_opens_the_shared_or_the_local_rc(home, remote, monkeypatch, capsys):
    init('--data', remote())
    log = home / 'edited'
    monkeypatch.setenv('EDITOR', f'sh -c \'echo "$0" >> {log}\'')
    monkeypatch.delenv('VISUAL', raising=False)
    capsys.readouterr()
    assert mobilize.main(['-e']) == 0
    assert 'is shared: commit it' in capsys.readouterr().out
    assert mobilize.main(['-e', 'local']) == 0
    assert log.read_text().split() == [str(home / '.task' / 'config' / 'mobilize.rc'),
                                       str(home / '.task' / 'local.rc')]


def test_edit_before_init_says_so(home, capsys):
    assert mobilize.main(['-e']) == 2
    assert 'run `mobilize init` first' in capsys.readouterr().out


def test_mobile_station_starts_with_hooks_off(home, remote):
    mobilize.main(['init', '--data', remote(), '--station', 'p1', '--platform', 'mobile', '--no-web'])
    rc = mobilize.read_rc(home / '.task' / 'local.rc')
    assert rc['hooks'] == 'off' and rc['tw.platforms'] == 'mobile'


def test_a_second_station_is_added_to_mobilize_rc_keeping_the_rest(home, remote):
    init('--data', remote())
    path = home / '.task' / 'config' / 'mobilize.rc'
    path.write_text(path.read_text() + 'mobilize.station.t1.note = my laptop\n')
    (home / '.task' / 'local.rc').unlink()
    mobilize.main(['init', '--station', 't2', '--platform', 'mobile', '--no-web'])
    st = mobilize.stations(mobilize.read_rc(path))
    assert st['t1'] == {'platform': 'desktop', 'note': 'my laptop'}
    assert st['t2'] == {'platform': 'mobile'}


def test_push_urls_from_mobilize_rc_reach_a_new_clone(home, remote, tmp_path):
    url = remote()
    init('--data', url)
    t = home / '.task'
    rc = t / 'config' / 'mobilize.rc'
    rc.write_text(rc.read_text().replace(f'mobilize.data.push = {url}',
                                         f'mobilize.data.push = {url}, /elsewhere/mirror.git'))
    sh('git', '-C', str(t), 'commit', '-qam', 'push to a mirror too')
    assert 'mobilize.rc' in sh('git', '-C', str(t), 'show', '--stat', 'HEAD~1'), 'init committed it'
    sh('git', '-C', str(t), 'push', '-q', url, 'HEAD:master')
    second = tmp_path / 'home2'
    second.mkdir()
    os.environ['HOME'] = str(second)
    mobilize.main(['init', '--data', url, '--station', 't2', '--no-web'])
    pushes = sh('git', '-C', str(second / '.task'), 'remote', 'get-url', '--push', '--all', 'origin').split()
    assert pushes == [url, '/elsewhere/mirror.git']


def test_check_finds_dangling_links_and_orphan_gitlinks(home, remote, capsys):
    init('--data', remote())
    t = home / '.task'
    (t / 'scripts' / 'old').symlink_to('/nowhere/at/all')
    sub = t / 'themes'
    sub.mkdir()
    sh('git', 'init', '-q', cwd=sub)
    (sub / 'a.theme').write_text('x')
    sh('git', 'add', '-A', cwd=sub)
    sh('git', 'commit', '-qm', 'x', cwd=sub)
    sh('git', '-C', str(t), 'add', 'themes')
    capsys.readouterr()
    code = mobilize.main(['check'])
    out = capsys.readouterr().out
    assert code >= 1
    assert 'scripts/old → /nowhere/at/all' in out
    assert 'themes: recorded as a submodule' in out


def test_check_names_another_machines_home(home, remote, capsys):
    files = dict(SEED)
    files['config/included.rc'] += 'include /home/someone/.task/config/x.rc\n'
    init('--data', remote(files))
    capsys.readouterr()
    mobilize.main(['check'])
    assert "another machine's home: /home/someone" in capsys.readouterr().out


def test_check_flags_an_include_naming_this_stations_own_home(home, remote, capsys):
    init('--data', remote())
    inc = home / '.task' / 'config' / 'included.rc'
    inc.write_text(inc.read_text() + f'include {home}/.task/config/events.rc\n')
    capsys.readouterr()
    mobilize.main(['check'])
    assert 'only works on this station' in capsys.readouterr().out


def test_check_without_a_clone_fails(home, capsys):
    assert mobilize.main(['check']) == 2
    assert 'not a git repo' in capsys.readouterr().out


def test_rc_templates_read_back(home):
    rc_path = home / 'm.rc'
    rc_path.write_text(mobilize.mobilize_rc_text(['git@a:x.git', 'git@b:x.git'], 's5', 'mobile', ssh='s5'))
    rc = mobilize.read_rc(rc_path)
    assert mobilize._list(rc['mobilize.data.push']) == ['git@a:x.git', 'git@b:x.git']
    assert mobilize.stations(rc) == {'s5': {'platform': 'mobile', 'ssh': 's5'}}
    (home / 'l.rc').write_text(mobilize.local_rc_text('s5', 'mobile'))
    assert mobilize.read_rc(home / 'l.rc') == {'gittw.device': 's5', 'tw.platforms': 'mobile', 'hooks': 'off'}


def test_launcher_starts_the_server_only_when_it_is_down():
    text = mobilize.launcher_text(Path('/x/tw-web'), '/usr/bin/python')
    assert 'if ! up && ! looping; then' in text
    assert 'cd "/x/tw-web"' in text and '"/usr/bin/python" app.py' in text
    assert text.rstrip().endswith('termux-open-url http://localhost:$port/')


def _free_port():
    with socket.socket() as so:
        so.bind(('127.0.0.1', 0))
        return so.getsockname()[1]


def _wait(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


# Any real shared library: the launcher's LD_PRELOAD must point at a loadable one.
LIBC_STANDIN = next((p for p in ('/lib/x86_64-linux-gnu/libm.so.6', '/lib/aarch64-linux-gnu/libm.so.6',
                                 '/usr/lib/libm.so.6', '/lib64/libm.so.6') if os.path.exists(p)), None)


@pytest.fixture
def launcher(tmp_path):
    if not LIBC_STANDIN:
        pytest.skip('no libm to stand in for termux-exec')
    """The real launcher script, run with sh against a stand-in app.py on a free port."""
    port = _free_port()
    web = tmp_path / 'web'
    web.mkdir()
    (web / 'app.py').write_text(
        'import http.server\n'
        f'http.server.HTTPServer(("127.0.0.1", {port}), http.server.SimpleHTTPRequestHandler).serve_forever()\n')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    for name in ('termux-wake-lock', 'termux-wake-unlock', 'termux-open-url'):
        (bin_ / name).write_text(f'#!/bin/sh\necho {name} "$@" >> {tmp_path}/termux.log\n')
        (bin_ / name).chmod(0o755)
    prefix = tmp_path / 'prefix'
    (prefix / 'lib').mkdir(parents=True)
    lib = prefix / 'lib' / 'libtermux-exec-ld-preload.so'
    shutil.copy(LIBC_STANDIN, lib)                   # a real library, so the preload loads quietly
    script = tmp_path / 'tw-web'
    old_prefix, os.environ['PREFIX'] = os.environ.get('PREFIX'), str(prefix)
    old_task, os.environ['TW_TASK_DIR'] = os.environ.get('TW_TASK_DIR'), str(tmp_path / '.task')
    try:
        script.write_text(mobilize.launcher_text(web, sys.executable, port=port))
    finally:
        for k, v in (('PREFIX', old_prefix), ('TW_TASK_DIR', old_task)):
            os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
    run = tmp_path / 'run'
    env = {k: v for k, v in os.environ.items() if k != 'LD_PRELOAD'}   # bare, as from the widget
    env.update(HOME=str(tmp_path), XDG_RUNTIME_DIR=str(run), PATH=f"{bin_}:{os.environ['PATH']}")
    paths = SimpleNamespace(script=script, port=port, env=env, pidf=run / 'tw-web' / 'tw-web.pid',
                            loopf=run / 'tw-web' / 'tw-web.loop', log=tmp_path / '.cache' / 'tw-web' / 'server.out',
                            termux=tmp_path / 'termux.log', lib=lib, scripts=tmp_path / '.task' / 'scripts')
    paths.go = lambda *a: subprocess.run(['sh', str(script), *a], env=env, capture_output=True, text=True, timeout=30)
    paths.up = lambda: mobilize.web_up(port)
    yield paths
    for f in (paths.pidf, paths.loopf):              # never leave a server or loop behind
        try:
            os.kill(int(f.read_text()), 9)
        except (OSError, ValueError):
            pass


def test_launcher_start_runs_the_server_in_a_loop_that_survives_a_crash(launcher):
    r = launcher.go('--start')
    assert r.returncode == 0, r.stderr
    assert _wait(launcher.up), launcher.log.read_text() if launcher.log.exists() else 'no log'
    assert 'termux-open-url' not in launcher.termux.read_text(), '--start opens no browser'
    assert 'termux-wake-lock' in launcher.termux.read_text()
    first = int(launcher.pidf.read_text())
    os.kill(first, 9)                                # Android (or a crash) kills the server
    assert _wait(lambda: launcher.pidf.exists() and int(launcher.pidf.read_text()) != first and launcher.up())
    assert 'starting it again' in launcher.log.read_text()
    launcher.go('--start')                           # already running: no second loop
    assert launcher.log.read_text().count('mobilize: starting tw-web') == 1


def test_launcher_gives_a_widget_started_server_termux_exec_and_the_fleet_scripts(launcher):
    launcher.go('--start')
    assert _wait(launcher.up)
    env = mobilize.server_environ(launcher.pidf)
    assert env['LD_PRELOAD'] == str(launcher.lib), 'else every #!/usr/bin/env hook fails'
    assert env['PATH'].split(':')[0] == str(launcher.scripts)


def test_every_run_takes_the_wake_lock_again(launcher):
    # 2026-10-23: s5's lock was gone with the server still up, so Termux and sshd slept
    launcher.go('--start')
    assert _wait(launcher.up)
    launcher.go('--start')                           # already running
    assert launcher.termux.read_text().count('termux-wake-lock') == 2


def test_an_0_6_launcher_is_old_too():
    d = Path('/x/tw-web')
    assert mobilize.is_old_launcher(mobilize._launcher_text_0_6(d, '/usr/bin/python3'), d)


def test_an_0_5_launcher_is_old_too():
    d = Path('/x/tw-web')
    assert mobilize.is_old_launcher(mobilize._launcher_text_0_5(d, '/usr/bin/python3'), d)


def test_launcher_loop_does_not_restart_a_server_stopped_on_purpose(launcher):
    launcher.go('--start')
    assert _wait(launcher.up)
    pid = int(launcher.pidf.read_text())
    launcher.pidf.unlink()                           # what tw-web's Stop does, then SIGTERM
    os.kill(pid, 15)
    assert _wait(lambda: not launcher.loopf.exists())
    assert not launcher.up() and 'not restarting' in launcher.log.read_text()
    assert 'termux-wake-unlock' in launcher.termux.read_text()


def test_launcher_without_start_opens_the_browser(launcher):
    launcher.go()
    assert launcher.up()
    assert f'termux-open-url http://localhost:{launcher.port}/' in launcher.termux.read_text()


def test_an_old_launcher_is_recognised_whichever_python_it_named():
    d = Path('/x/tw-web')
    assert mobilize.is_old_launcher(mobilize._launcher_text_0_4(d, '/usr/bin/python'), d)
    assert not mobilize.is_old_launcher(mobilize._launcher_text_0_4(d, '/usr/bin/python') + 'echo mine\n', d)
    assert not mobilize.is_old_launcher(mobilize.launcher_text(d, '/usr/bin/python'), d)


def test_autostart_block_is_added_once_and_rewritten_in_place():
    text = 'export PATH=x\n'
    once = mobilize.with_autostart(text)
    assert once.startswith(text) and mobilize.bashrc_autostart(once) == 'current'
    assert mobilize.with_autostart(once) == once
    stale = once.replace('--start; fi', '--start; fi\necho old')
    assert mobilize.bashrc_autostart(stale) == 'old'
    assert mobilize.with_autostart(stale) == once
    assert mobilize.bashrc_autostart(text) is None


def test_init_on_termux_writes_the_autostart_block_and_replaces_an_old_launcher(home, remote, monkeypatch, capsys):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    web = home / 'tw-web'
    web.mkdir()
    (web / 'app.py').write_text('')
    shortcut = home / '.shortcuts' / 'tw-web'
    shortcut.parent.mkdir()
    shortcut.write_text(mobilize._launcher_text_0_4(web, '/data/data/com.termux/files/usr/bin/python'))  # not python3
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: web)
    init = mobilize.Init.__new__(mobilize.Init)
    init.dry, init.web, init.worst, init.out = False, True, mobilize.OK, lambda *a: None
    init.note = lambda status, step, detail: None
    init.act = lambda step, detail, fn: (fn(), True)[1]
    (web / 'tw-logo.png').write_bytes(b'PNG logo')
    assert init.step_launcher() and init.step_icon() and init.step_autostart()
    icon = home / '.shortcuts' / 'icons' / 'tw-web.png'
    assert icon.read_bytes() == b'PNG logo'
    icon.write_bytes(b'mine')
    assert init.step_icon() and icon.read_bytes() == b'mine', 'an icon already there is kept'
    assert shortcut.read_text() == mobilize.launcher_text(web, mobilize.web_python(web))
    assert mobilize.bashrc_autostart((home / '.bashrc').read_text()) == 'current'
    (home / '.task').mkdir(exist_ok=True)
    (home / '.task' / 'local.rc').write_text('mobilize.web.autostart = no\n')
    assert not mobilize.autostart_wanted()


def test_init_replaces_the_launcher_without_touching_the_file_a_running_loop_reads(home, remote, monkeypatch):
    # 2026-10-23: init rewrote ~/.shortcuts/tw-web in place under s5's running `sh … --loop`; sh reads
    # its script as it goes, so when the loop ended it would read on in the new text. A new file
    # renamed over the old leaves the running shell its own copy.
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    web = home / 'tw-web'
    web.mkdir()
    (web / 'app.py').write_text('')
    shortcut = home / '.shortcuts' / 'tw-web'
    shortcut.parent.mkdir()
    shortcut.write_text(mobilize._launcher_text_0_6(web, mobilize.web_python(web)))
    running = open(shortcut)                         # what the loop's sh holds open
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: web)
    init = mobilize.Init.__new__(mobilize.Init)
    init.dry, init.web, init.worst, init.out = False, True, mobilize.OK, lambda *a: None
    init.note = lambda status, step, detail: None
    init.act = lambda step, detail, fn: (fn(), True)[1]
    assert init.step_launcher()
    assert shortcut.read_text() == mobilize.launcher_text(web, mobilize.web_python(web))
    assert running.read() == mobilize._launcher_text_0_6(web, mobilize.web_python(web))
    assert os.access(shortcut, os.X_OK)
    running.close()


def _termux_init(notes):
    init = mobilize.Init.__new__(mobilize.Init)
    init.dry, init.web, init.worst, init.out = False, True, mobilize.OK, lambda *a: None
    init.note = lambda status, step, detail: notes.append((status, detail))
    init.act = lambda step, detail, fn: (fn(), True)[1]
    return init


def test_init_on_termux_gives_nb_its_quick_note_buttons_once_nb_is_installed(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    monkeypatch.setenv('PATH', str(bin_))
    notes = []
    init = _termux_init(notes)
    scripts = mobilize.nb_scripts()
    assert init.step_nb() and not any(p.exists() for p in scripts), 'no nb: nothing written'
    assert notes[-1][0] == mobilize.SKIP

    for tool in ('nb', 'termux-dialog'):
        (bin_ / tool).write_text('#!/bin/sh\n')
        (bin_ / tool).chmod(0o755)
    notes.clear()
    assert init.step_nb()
    for path, text in scripts.items():
        assert path.read_text() == text and os.access(path, os.X_OK)
    icons = [home / '.shortcuts' / 'icons' / f'{name}.png' for name in ('nb-note', 'nb-quick')]
    for icon in icons:
        assert icon.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'), "nb's logo, where Termux:Widget looks"
    assert not any(s == mobilize.YOU for s, _ in notes), 'termux-dialog is there'
    icons[0].write_bytes(b'mine')

    mine = home / 'bin' / 'termux-url-opener'
    mine.write_text('#!/bin/sh\necho my own opener\n')
    (bin_ / 'termux-dialog').unlink()
    notes.clear()
    assert init.step_nb()
    assert mine.read_text() == '#!/bin/sh\necho my own opener\n', 'one edited by hand is left alone'
    assert icons[0].read_bytes() == b'mine', 'an icon already there is kept'
    assert [s for s, _ in notes] == [mobilize.OK, mobilize.OK, mobilize.WARN, mobilize.OK, mobilize.OK, mobilize.YOU]
    assert 'termux-api' in notes[-1][1]


def test_nb_scripts_are_valid_shell():
    for path, text in mobilize.nb_scripts().items():
        shell = 'bash' if text.startswith('#!/data/data/com.termux/files/usr/bin/bash') else 'sh'
        r = subprocess.run([shell, '-n'], input=text, capture_output=True, text=True)
        assert r.returncode == 0, f'{path.name}: {r.stderr}'


def test_init_on_termux_gives_hledger_web_a_button_once_it_is_installed(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    prefix = tmp_path / 'usr'
    monkeypatch.setenv('PREFIX', str(prefix))
    notes = []
    init = _termux_init(notes)
    launcher = home / '.shortcuts' / 'hledger-web'
    icon = home / '.shortcuts' / 'icons' / 'hledger-web.png'
    assert init.step_hledger_web() and not launcher.exists(), 'no hledger-web: nothing written'
    assert notes[-1][0] == mobilize.SKIP

    debian = prefix / 'var' / 'lib' / 'proot-distro' / 'containers' / 'debian' / 'rootfs' / 'usr' / 'bin'
    debian.mkdir(parents=True)
    (debian / 'hledger-web').write_text('')
    notes.clear()
    assert init.step_hledger_web()
    assert launcher.read_text() == mobilize.HLEDGER_WEB_TEXT and os.access(launcher, os.X_OK)
    assert icon.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'), "hledger's logo, where Termux:Widget looks"
    assert mobilize.hledger_web_where() == 'debian'

    launcher.write_text('#!/bin/sh\necho mine\n')
    icon.write_bytes(b'mine')
    notes.clear()
    assert init.step_hledger_web()
    assert launcher.read_text() == '#!/bin/sh\necho mine\n', 'one edited by hand is left alone'
    assert icon.read_bytes() == b'mine', 'an icon already there is kept'
    assert [s for s, _ in notes] == [mobilize.WARN, mobilize.OK]

    (prefix / 'bin').mkdir()
    (prefix / 'bin' / 'hledger-web').write_text('')
    assert mobilize.hledger_web_where() == 'termux', 'a native one (a future Termux package) comes first'


def test_hledger_web_launcher_is_valid_shell():
    r = subprocess.run(['sh', '-n'], input=mobilize.HLEDGER_WEB_TEXT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert f'port={mobilize.HLEDGER_WEB_PORT}' in mobilize.HLEDGER_WEB_TEXT


def test_init_on_termux_gives_t_its_quick_button_once_t_is_there(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    monkeypatch.setenv('PATH', str(bin_))
    notes = []
    init = _termux_init(notes)
    script = home / '.shortcuts' / 'tasks' / 't-quick'
    icons = home / '.shortcuts' / 'icons'
    assert init.step_t_quick() and not script.exists(), 'no t: nothing written'
    assert notes[-1][0] == mobilize.SKIP

    t = home / '.task' / 'scripts' / 't'
    t.parent.mkdir(parents=True, exist_ok=True)
    t.write_text('#!/bin/sh\n')
    notes.clear()
    assert init.step_t_quick()
    assert script.read_text() == mobilize.T_QUICK_TEXT and os.access(script, os.X_OK)
    for name in ('.t-quick-in.png', '.t-quick-out.png', '.t-quick-dots.png', 't-quick.png'):
        assert (icons / name).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'), name
    assert (icons / 't-quick.png').read_bytes() == (icons / '.t-quick-out.png').read_bytes(), 'starts red'
    assert notes[-1][0] == mobilize.YOU and 'termux-api' in notes[-1][1]

    script.write_text('#!/bin/sh\necho mine\n')
    (bin_ / 'termux-dialog').write_text('#!/bin/sh\n')
    (bin_ / 'termux-dialog').chmod(0o755)
    notes.clear()
    assert init.step_t_quick()
    assert script.read_text() == '#!/bin/sh\necho mine\n', 'one edited by hand is left alone'
    assert [s for s, _ in notes] == [mobilize.WARN, mobilize.OK, mobilize.OK, mobilize.OK, mobilize.OK]


def test_t_quick_is_valid_bash():
    r = subprocess.run(['bash', '-n'], input=mobilize.T_QUICK_TEXT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_nb_quick_notes_go_to_mobile_and_old_scripts_are_replaced(home, tmp_path, monkeypatch):
    for path, text in mobilize.nb_scripts().items():
        if path.name != 'termux-url-opener':
            assert '${to}add' in text and 'NB_AUTO_SYNC=0' in text, path.name
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    for tool in ('nb', 'termux-dialog', 'termux-toast'):
        (bin_ / tool).write_text('#!/bin/sh\n')
        (bin_ / tool).chmod(0o755)
    monkeypatch.setenv('PATH', str(bin_))
    old = '#!/bin/sh\n# an nb-quick an older mobilize wrote\n'
    monkeypatch.setitem(mobilize.OLD_SCRIPTS, 'nb-quick',
                        {mobilize.hashlib.sha256(old.encode()).hexdigest()})
    quick = home / '.shortcuts' / 'tasks' / 'nb-quick'
    note = home / '.shortcuts' / 'nb-note'
    quick.parent.mkdir(parents=True)
    quick.write_text(old)
    note.write_text('#!/bin/sh\necho mine\n')
    notes = []
    assert _termux_init(notes).step_nb()
    assert quick.read_text() == mobilize.nb_scripts()[quick], 'an untouched old one is replaced'
    assert note.read_text() == '#!/bin/sh\necho mine\n', 'an edited one is left alone'


def test_init_on_termux_gives_nb_m_sync_and_turns_nb_auto_sync_off(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    monkeypatch.setenv('PATH', f'{bin_}:/usr/bin:/bin')
    notes = []
    init = _termux_init(notes)
    script = home / '.shortcuts' / 'tasks' / 'm-sync'
    icons = home / '.shortcuts' / 'icons'
    assert init.step_m_sync() and not script.exists(), 'no nb: nothing written'
    assert notes[-1][0] == mobilize.SKIP

    calls = tmp_path / 'nb-calls'
    (bin_ / 'nb').write_text(f'#!/bin/sh\necho "$@" >> {calls}\n[ "$1" = settings ] && echo 1\nexit 0\n')
    (bin_ / 'nb').chmod(0o755)
    notes.clear()
    assert init.step_m_sync()
    assert script.read_text() == mobilize.M_SYNC_TEXT and os.access(script, os.X_OK)
    for name in ('.m-sync-ok.png', '.m-sync-offline.png', '.m-sync-error.png', 'm-sync.png'):
        assert (icons / name).read_bytes().startswith(b'\x89PNG\r\n\x1a\n'), name
    assert (icons / 'm-sync.png').read_bytes() == (icons / '.m-sync-offline.png').read_bytes(), 'amber until it syncs'
    assert 'set auto_sync 0' in calls.read_text()
    assert notes[-1][0] == mobilize.YOU and 'termux-api' in notes[-1][1]

    script.write_text('#!/bin/sh\necho mine\n')
    notes.clear()
    assert init.step_m_sync()
    assert script.read_text() == '#!/bin/sh\necho mine\n', 'one edited by hand is left alone'
    assert notes[0][0] == mobilize.WARN


def test_m_sync_schedule(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    monkeypatch.setenv('PATH', f'{bin_}:/usr/bin:/bin')
    calls, pending = tmp_path / 'calls', tmp_path / 'pending'
    (bin_ / 'termux-job-scheduler').write_text(
        f'#!/bin/sh\necho "$@" >> {calls}\n[ "$1" = --pending ] && cat {pending}\nexit 0\n')
    (bin_ / 'termux-job-scheduler').chmod(0o755)
    job = home / '.termux' / 'm-sync-job'
    notes = []
    init = _termux_init(notes)

    pending.write_text('No jobs found\n')
    init.schedule_m_sync(job)
    assert (f'--job-id 7301 --script {job} --period-ms 900000 --network any --persisted true'
            in calls.read_text())

    pending.write_text(f'Pending Job 7301: {job}    (periodic: 900000ms) (persisted) (battery not low)\n')
    calls.write_text('')
    notes.clear()
    init.schedule_m_sync(job)
    assert calls.read_text() == '--pending\n' and notes[-1][0] == mobilize.OK, 'already there: left alone'

    monkeypatch.setattr(mobilize, 'settings', lambda: {'mobilize.msync.every': '30'})
    init.schedule_m_sync(job)
    assert '--period-ms 1800000' in calls.read_text(), 'a new period replaces it'

    monkeypatch.setattr(mobilize, 'settings', lambda: {'mobilize.msync.every': 'off'})
    init.schedule_m_sync(job)
    assert '--cancel --job-id 7301' in calls.read_text()


def test_m_sync_every():
    assert mobilize.m_sync_every({}) == 15
    assert mobilize.m_sync_every({'mobilize.msync.every': '5'}) == 15, "Android's floor"
    assert mobilize.m_sync_every({'mobilize.msync.every': '60m'}) == 60
    assert mobilize.m_sync_every({'mobilize.msync.every': 'off'}) == 0
    assert mobilize.m_sync_every({'mobilize.msync.every': 'often'}) == 15


def test_an_untouched_older_m_sync_is_replaced(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    (bin_ / 'nb').write_text('#!/bin/sh\nexit 0\n')
    (bin_ / 'nb').chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_}:/usr/bin:/bin')
    old = '#!/bin/sh\n# an m-sync an older mobilize wrote\n'
    monkeypatch.setitem(mobilize.OLD_SCRIPTS, 'm-sync', {mobilize.hashlib.sha256(old.encode()).hexdigest()})
    script = home / '.shortcuts' / 'tasks' / 'm-sync'
    script.parent.mkdir(parents=True)
    script.write_text(old)
    assert _termux_init([]).step_m_sync()
    assert script.read_text() == mobilize.M_SYNC_TEXT
    job = home / '.termux' / 'm-sync-job'
    assert job.read_text() == mobilize.M_SYNC_JOB_TEXT and os.access(job, os.X_OK)


def test_init_collects_the_phone_data_in_mobile(home, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    monkeypatch.delenv('NB_DIR', raising=False)
    notes = []
    init = _termux_init(notes)
    init.station = 's5'
    assert init.step_collect() and notes[-1][0] == mobilize.SKIP, 'no shared mobile notebook yet'

    mobile = home / '.nb' / 'mobile'
    subprocess.run(['git', 'init', '-q', str(mobile)], check=True)
    subprocess.run(['git', '-C', str(mobile), 'remote', 'add', 'origin', 'git@x:y.git'], check=True)
    (mobile / 'accounts.journal').write_text('account Assets:cash\n')
    old = home / '.hledger.journal'
    old.write_text('\n2026-10-30 Gas\n    Expenses:auto:fuel  50\n    assets:cash\n')
    t = home / '.task' / 'scripts' / 't'
    t.parent.mkdir(parents=True, exist_ok=True)
    t.write_text('#!/bin/sh\n')
    clock = home / '.task' / 'time' / 'tw.timeclock'
    clock.parent.mkdir(parents=True)
    clock.write_text('i 2026/10/30 09:00:00 work\n')
    notes.clear()
    assert init.step_collect()
    journal = mobile / 's5.journal'
    text = journal.read_text()
    assert 'include accounts.journal' in text and text.rstrip().endswith('assets:cash'), 'the entries moved'
    assert old.is_symlink() and old.resolve() == journal.resolve()
    assert list(home.glob('.hledger.journal.pre-mobilize-*')), 'the old file is kept aside'
    assert notes[-1][0] == mobilize.WARN and 'clocked in' in notes[-1][1], "t's files wait for a clock-out"
    assert 'timelog.file' not in mobilize.read_rc(mobilize.local_rc())

    clock.write_text('i 2026/10/30 09:00:00 work\no 2026/10/30 10:00:00\n')
    notes.clear()
    assert init.step_collect()
    rc = mobilize.read_rc(mobilize.local_rc())
    assert rc['timelog.file'] == '~/.nb/mobile/s5.timeclock'
    assert rc['timelog.timedot_file'] == '~/.nb/mobile/s5.timedot'
    notes.clear()
    assert init.step_collect() and all(s == mobilize.OK for s, _ in notes), notes
    assert journal.read_text() == text, 'nothing moved twice'


def test_m_sync_asks_tw_web_to_check_for_its_update(tmp_path):
    """0.10.2 (djp 2026-11-05): tw-web fetched its upstream hourly, so its update pill came up to
    an hour late; every m-sync run (every 15 minutes, or by hand) asks it to check now, in the
    background, whether or not there are notebooks to sync."""
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    for tool in ('bash', 'sed', 'tail', 'mv', 'mkdir', 'rmdir', 'cat', 'date', 'printf', 'sleep'):
        if shutil.which(tool):
            (bin_ / tool).symlink_to(shutil.which(tool))
    log = tmp_path / 'curl.log'
    (bin_ / 'curl').write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    (bin_ / 'curl').chmod(0o755)
    h = tmp_path / 'h'
    (h / '.task').mkdir(parents=True)
    (h / 'nb').mkdir()
    env = dict(os.environ, HOME=str(h), NB_DIR=str(h / 'nb'), M_SYNC_BIN=str(bin_),
               M_SYNC_LOG=str(tmp_path / 'log'), TMPDIR=str(tmp_path))
    script = tmp_path / 'm-sync'
    script.write_text(mobilize.M_SYNC_TEXT)
    r = subprocess.run(['bash', str(script), '--quiet'], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    for _ in range(50):
        if log.exists():
            break
        time.sleep(0.1)
    args = log.read_text().split()
    assert 'POST' in args and 'http://localhost:5000/api/version/check' in args


def test_the_0_10_1_m_sync_is_replaced_when_untouched():
    assert '960697077910ee4208b6b990b98193cb6a4c6cf64b3a7a18e6e4efa1b6e6955a' in mobilize.OLD_SCRIPTS['m-sync']


@pytest.mark.parametrize('answer,rc,back', [
    ('No jobs found', '', '900000'),
    ('No jobs found', 'mobilize.msync.every = 30m  # less often\n', '1800000'),
    ('No jobs found', 'mobilize.msync.every = 5\n', '900000'),       # Android's floor
    ('No jobs found', 'mobilize.msync.every = off\n', None),
    ('Pending Job 7302: x\nPending Job 7301: y', '', None),            # there
    ('Pending Job 7302: x', '', '900000'),                             # only the after-save one
    ('', '', None),                                                    # no answer: leave it
])
def test_m_sync_puts_a_dropped_job_back(tmp_path, answer, rc, back):
    """Android dropped job 7301 on s5 on 2026-11-07, 'persisted' or not; nobody noticed for six weeks."""
    bin_, h, calls = tmp_path / 'bin', tmp_path / 'h', tmp_path / 'calls'
    bin_.mkdir()
    (h / '.task').mkdir(parents=True)
    (h / 'nb').mkdir()
    (h / '.termux').mkdir()
    (h / '.task' / 'local.rc').write_text(rc)
    (tmp_path / 'answer').write_text(answer)
    js, job = bin_ / 'termux-job-scheduler', h / '.termux' / 'm-sync-job'
    js.write_text(f'#!/bin/sh\n[ "$1" = --pending ] && exec cat {tmp_path / "answer"}\necho "$@" >> {calls}\n')
    job.write_text(mobilize.M_SYNC_JOB_TEXT)
    for p in (js, job):
        p.chmod(0o755)
    script = tmp_path / 'm-sync'
    script.write_text(mobilize.M_SYNC_TEXT)
    env = dict(os.environ, HOME=str(h), NB_DIR=str(h / 'nb'), M_SYNC_BIN=str(bin_),
               M_SYNC_LOG=str(tmp_path / 'log'), TMPDIR=str(tmp_path))
    r = subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    if back is None:
        assert not calls.exists()
    else:
        assert calls.read_text() == (f'--job-id 7301 --script {job} --period-ms {back} '
                                     '--network any --persisted true\n')
        assert 'job was gone: back' in (tmp_path / 'log').read_text()


def test_m_sync_is_valid_bash():
    r = subprocess.run(['bash', '-n'], input=mobilize.M_SYNC_TEXT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which('nb'), reason='needs nb')
def test_m_sync_between_two_stations(tmp_path):
    """Two stations, one bare remote: notes travel both ways, a note changed on both sides ends
    as the remote's version plus a conflict copy (never markers), and a notebook whose history
    is unrelated to the remote's is refused without touching the remote."""
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    for tool in ('bash', 'python3', 'hledger'):
        if shutil.which(tool):
            (bin_ / tool).symlink_to(shutil.which(tool))
    (bin_ / 'nb').symlink_to(os.path.realpath(shutil.which('nb')))
    script = tmp_path / 'm-sync'
    script.write_text(mobilize.M_SYNC_TEXT)
    remote = tmp_path / 'remote.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(remote)], check=True)
    (tmp_path / 'tmp').mkdir()

    def station(name):
        h = tmp_path / f'h{name}'
        (h / '.task').mkdir(parents=True)
        (h / '.task' / 'local.rc').write_text(f'gittw.device={name}\n')
        (h / '.gitconfig').write_text('[user]\n\tname = t\n\temail = t@t\n')
        env = dict(os.environ, HOME=str(h), NB_DIR=str(h / 'nb'), M_SYNC_BIN=str(bin_),
                   M_SYNC_LOG=str(h / 'log'), TMPDIR=str(tmp_path / 'tmp'), NB_AUTO_SYNC='0')
        nb = lambda *a: subprocess.run(['nb', *a], env=env, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True)
        sync = lambda: subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True)
        nb('init')
        return h / 'nb', nb, sync

    a, nb_a, sync_a = station('A')
    nb_a('notebooks', 'add', 'mob')
    for args in (('branch', '-m', 'mob'), ('remote', 'add', 'origin', remote.as_uri()),
                 ('push', '-q', '-u', 'origin', 'mob')):
        subprocess.run(['git', '-C', str(a / 'mob'), *args], check=True, capture_output=True)
    b, nb_b, sync_b = station('B')
    nb_b('notebooks', 'add', 'mob', remote.as_uri(), 'mob')
    assert (b / 'mob' / '.git').exists()

    nb_a('mob:add', '--title', 'From A', '--content', 'a')
    (b / 'mob' / 'plain.md').write_text('saved by another app\n')
    for sync in (sync_a, sync_b, sync_a):
        r = sync()
        assert r.returncode == 0 and '✓' in r.stdout, r.stdout + r.stderr
    r = subprocess.run(['bash', str(script), '--quiet'], env=dict(os.environ, HOME=str(tmp_path / 'hB'),
                       NB_DIR=str(b), M_SYNC_BIN=str(bin_), M_SYNC_LOG=str(tmp_path / 'qlog'),
                       TMPDIR=str(tmp_path / 'tmp')), capture_output=True, text=True)
    assert r.returncode == 0 and 'mob ✓' in r.stdout, "a scheduled (--quiet) run"
    assert {p.name for p in (a / 'mob').glob('*.md')} == {'from_a.md', 'plain.md'}
    assert not (a / 'home' / '.m-sync.json').exists(), 'home has no remote: not synced'

    if shutil.which('hledger'):
        journal = b / 'mob' / 'B.journal'
        remote_head = lambda: subprocess.run(['git', '-C', str(remote), 'rev-parse', 'mob'],
                                             capture_output=True, text=True).stdout
        journal.write_text('2026-10-30 Gas\n    expenses:fuel  50\n    assets:cash\n')
        assert sync_b().returncode == 0, 'a journal that parses is pushed'
        journal.write_text('2026-10-30 Gas\n    expenses:fuel  50\n    assets:cash  -40\n')
        before = remote_head()
        r = sync_b()
        assert r.returncode == 1 and 'B.journal fails hledger check' in r.stdout, r.stdout
        assert remote_head() == before, "one that doesn't stays here"
        journal.write_text('2026-10-30 Gas\n    expenses:fuel  50\n    assets:cash  -50\n')
        assert sync_b().returncode == 0, 'fixed, it goes'
        sync_a()
        assert (a / 'mob' / 'B.journal').read_text().endswith('-50\n')

    (a / 'mob' / 'from_a.md').write_text('A edit\n')
    (b / 'mob' / 'from_a.md').write_text('B edit\n')
    sync_a()
    r = sync_b()
    assert r.returncode == 1 and 'from_a.conflict-B.md' in r.stdout
    assert (b / 'mob' / 'from_a.md').read_text() == 'A edit\n'
    assert (b / 'mob' / 'from_a.conflict-B.md').read_text() == 'B edit\n'
    sync_a()
    assert (a / 'mob' / 'from_a.conflict-B.md').exists(), 'the copy travels'
    status = json.loads((a / 'mob' / '.m-sync.json').read_text())
    assert status['state'] == 'conflict' and status['conflicts'] == ['from_a.conflict-B.md']
    for d in (a, b):
        assert '<<<<<<<' not in ''.join(p.read_text() for p in (d / 'mob').glob('*.md'))
        st = subprocess.run(['git', '-C', str(d / 'mob'), 'status', '--porcelain'],
                            capture_output=True, text=True).stdout
        assert st == '', 'the status file stays out of git'

    c, nb_c, sync_c = station('C')
    nb_c('notebooks', 'add', 'mob')
    for args in (('branch', '-m', 'mob'), ('remote', 'add', 'origin', remote.as_uri()),
                 ('fetch', '-q', 'origin'), ('branch', '-q', '-u', 'origin/mob')):
        subprocess.run(['git', '-C', str(c / 'mob'), *args], check=True, capture_output=True)
    head = lambda: subprocess.run(['git', '-C', str(remote), 'rev-parse', 'mob'],
                                  capture_output=True, text=True).stdout
    before = head()
    r = sync_c()
    assert r.returncode == 1 and 'nothing in common' in r.stdout
    assert head() == before, 'the remote is untouched'


def test_ssh_urls():
    assert mobilize.is_ssh_url('git@codeberg.org:me/data.git')
    assert mobilize.is_ssh_url('ssh://git@host:22/x.git')
    assert not mobilize.is_ssh_url('https://codeberg.org/linuxcaffe/tw-web.git')
    assert not mobilize.is_ssh_url('/tmp/remote.git')
    assert mobilize.ssh_host('git@github.com:me/x.git') == 'github.com'


def test_waiting_for_a_key_under_tw_noninteract_asks_for_a_terminal(home, monkeypatch, capsys):
    monkeypatch.setenv('TW_NOINTERACT', '1')
    monkeypatch.setattr(mobilize, 'reachable', lambda url: (False, 'git@x: Permission denied (publickey).'))
    i = mobilize.Init(station='t1', out=lambda *a: None)
    assert i._wait_for_access('access', 'git@codeberg.org:me/data.git') is False
    err = capsys.readouterr().err
    sig = json.loads(err.strip().splitlines()[-1])
    assert sig['type'] == 'tw_needs_pty' and 'codeberg.org' in sig['reason']


# ── the hook pre-test ─────────────────────────────────────────────────────────

HOOKS = {
    'on-add_good.sh': '#!/bin/sh\nread t; echo "$t"\n',
    'on-add_bad.sh': '#!/bin/sh\nread t; echo "this hook refuses"; exit 1\n',
    'on-launch_slow.sh': '#!/bin/sh\nsleep 0.5\n',
    'on-add_writer.sh': '#!/bin/sh\nread t; touch "$HOME/.task/config/touched"; echo "$t"\n',
    'on-modify_good.sh': '#!/bin/sh\nread a; read b; echo "$b"\n',
}


@pytest.fixture
def station(home):
    t = home / '.task'
    (t / 'hooks').mkdir(parents=True)
    (t / 'config').mkdir()
    (t / 'scripts').mkdir()
    (t / '.taskrc').write_text(f'data.location=~/.task\nconfidential.path={home}/.task/config\n')
    (home / '.taskrc').symlink_to(t / '.taskrc')
    for name, text in HOOKS.items():
        (t / 'hooks' / name).write_text(text)
        (t / 'hooks' / name).chmod(0o755)
    (t / 'hooks' / 'on-add_off.sh').write_text('#!/bin/sh\nexit 1\n')
    return t


def test_pretest_judges_each_hook_and_all_together(station, capsys):
    rows = {h: (st, n) for h, st, r, tot, n in mobilize.hook_pretest()}
    assert rows['on-add_good.sh'][0] == 'ok'
    assert rows['on-modify_good.sh'][0] == 'ok'
    assert rows['on-add_bad.sh'][0] == 'fail' and 'this hook refuses' in rows['on-add_bad.sh'][1]
    assert rows['on-launch_slow.sh'][0] == 'warn' and 'every read' in rows['on-launch_slow.sh'][1]
    assert rows['(all together)'][0] == 'fail', 'the bad hook spoils the chain'
    assert rows['on-add_off.sh'] == ('skip', 'not executable: off')


def test_pretest_never_touches_the_real_task_dir(station):
    before = sorted(p.relative_to(station) for p in station.rglob('*'))
    mobilize.hook_pretest()
    assert sorted(p.relative_to(station) for p in station.rglob('*')) == before
    assert not (station / 'config' / 'touched').exists()
    assert not list(station.glob('*.data'))


def test_pretest_sandbox_points_real_home_paths_inside_it(station, tmp_path):
    t, env = mobilize._sandbox(tmp_path / 'sb')
    assert env['HOME'] == str(tmp_path / 'sb' / 'home') and env['TASKRC'] == str(t / '.taskrc')
    assert f'confidential.path={tmp_path}/sb/home/.task/config' in (t / '.taskrc').read_text()
    assert (t / 'scripts').is_symlink(), 'big read-only folders are linked, not copied'
    assert env['PYTHONDONTWRITEBYTECODE'] == '1', 'so a hook importing from scripts/ leaves no __pycache__ there'


def test_check_hooks_cli(station, capsys):
    code = mobilize.main(['check', '--hooks', '--json'])
    data = json.loads(capsys.readouterr().out)
    assert code == 2
    assert {d['hook'] for d in data} >= {'on-add_good.sh', '(all together)'}


# ── choosing a station's hooks ────────────────────────────────────────────────

def test_hooks_set_builds_the_station_folder_and_writes_local_rc(home, remote, capsys):
    files = dict(SEED)
    files.update({'hooks/on-add_need-priority.py': '#!/bin/sh\nread t; echo "$t"\n',
                  'hooks/on-exit_need-priority.py': '#!/bin/sh\n',
                  'hooks/on-exit_gittw.py': '#!/bin/sh\n',
                  'hooks/on-exit_recurrence.py': '#!/bin/sh\n',
                  'hooks/on-modify_need-priority-extra.py': '#!/bin/sh\n'})
    files['.gitignore'] += 'hooks.d/\n'
    init('--data', remote(files))
    t = home / '.task'
    assert mobilize.main(['hooks', '--set', 'need-priority,gittw']) == 0
    folder = t / 'hooks.d' / 't1'
    assert sorted(p.name for p in folder.iterdir()) == ['on-add_need-priority.py', 'on-exit_gittw.py',
                                                        'on-exit_need-priority.py']
    assert os.readlink(folder / 'on-exit_gittw.py') == '../../hooks/on-exit_gittw.py'
    rc = mobilize.read_rc(t / 'local.rc')
    assert rc['mobilize.hooks'] == 'need-priority, gittw'
    assert rc['hooks.location'] == '~/.task/hooks.d/t1' and rc['hooks'] == 'on'
    r = subprocess.run(['task', '_get', 'rc.hooks.location'], capture_output=True, text=True)
    assert r.stdout.strip() == str(t / 'hooks.d' / 't1'), 'task reads it (and expands the ~)'


def test_hooks_set_again_replaces_lines_and_drops_stale_links(home, remote):
    files = dict(SEED)
    files.update({'hooks/on-exit_gittw.py': '#!/bin/sh\n', 'hooks/on-add_time-defaults.py': '#!/bin/sh\n'})
    init('--data', remote(files))
    mobilize.main(['hooks', '--set', 'gittw'])
    mobilize.main(['hooks', '--set', 'time-defaults'])
    t = home / '.task'
    assert [p.name for p in (t / 'hooks.d' / 't1').iterdir()] == ['on-add_time-defaults.py']
    text = (t / 'local.rc').read_text()
    assert text.count('mobilize.hooks') == 1 and text.count('hooks.location') == 1


def test_hooks_overlooks_the_sequence_prefixes(home, remote):
    """on-add_aa-wikitags.py is the app wikitags, on-add_zz-gittw.py is gittw (0.11.1 left it out)"""
    files = dict(SEED)
    files.update({'hooks/on-add_aa-wikitags.py': '#!/bin/sh\n', 'hooks/on-add_aa-other.py': '#!/bin/sh\n',
                  'hooks/on-add_zz-gittw.py': '#!/bin/sh\n', 'hooks/on-exit_gittw.py': '#!/bin/sh\n',
                  'hooks/on-add_zzgittw.py': '#!/bin/sh\n'})
    init('--data', remote(files))
    assert mobilize.main(['hooks', '--set', 'wikitags,gittw']) == 0
    assert sorted(p.name for p in (home / '.task' / 'hooks.d' / 't1').iterdir()) == [
        'on-add_aa-wikitags.py', 'on-add_zz-gittw.py', 'on-exit_gittw.py']


def test_hooks_add_and_drop_change_the_list(home, remote, capsys):
    files = dict(SEED)
    files.update({f'hooks/on-add_{a}.py': '#!/bin/sh\n' for a in ('auto', 'agenda', 'need-priority')})
    init('--data', remote(files))
    rc = lambda: mobilize.read_rc(home / '.task' / 'local.rc').get('mobilize.hooks')
    links = lambda: sorted(p.name for p in (home / '.task' / 'hooks.d' / 't1').iterdir())
    assert mobilize.main(['hooks', '--add', 'auto']) == 0 and rc() is None     # every hook runs: don't narrow it
    assert mobilize.main(['hooks', '--drop', 'auto']) == 2 and rc() is None
    mobilize.main(['hooks', '--set', 'need-priority'])
    assert mobilize.main(['hooks', '--add', 'auto, need-priority,agenda']) == 0
    assert rc() == 'need-priority, auto, agenda' and len(links()) == 3
    assert mobilize.main(['hooks', '--drop', 'agenda,need-priority']) == 0
    assert rc() == 'auto' and links() == ['on-add_auto.py']
    capsys.readouterr()
    assert mobilize.main(['hooks', '--drop', 'nope']) == 0 and "'nope' isn't in the list: auto" in capsys.readouterr().out
    assert mobilize.main(['hooks', '--drop', 'auto']) == 2 and rc() == 'auto'  # none would mean every hook


def test_hooks_all_goes_back_to_every_hook(home, remote):
    files = dict(SEED)
    files['hooks/on-exit_gittw.py'] = '#!/bin/sh\n'
    init('--data', remote(files))
    mobilize.main(['hooks', '--set', 'gittw'])
    assert mobilize.main(['hooks', '--all']) == 0
    rc = mobilize.read_rc(home / '.task' / 'local.rc')
    assert 'hooks.location' not in rc and 'mobilize.hooks' not in rc
    assert not (home / '.task' / 'hooks.d').exists() or not list((home / '.task' / 'hooks.d').iterdir())


def test_hooks_names_an_app_with_no_hook(home, remote, capsys):
    init('--data', remote())
    capsys.readouterr()
    assert mobilize.main(['hooks', '--set', 'nonesuch']) == 1
    assert "no hook in" in capsys.readouterr().out


def test_check_says_when_the_folder_is_out_of_step(home, remote, capsys):
    files = dict(SEED)
    files['hooks/on-exit_gittw.py'] = '#!/bin/sh\n'
    init('--data', remote(files))
    mobilize.main(['hooks', '--set', 'gittw'])
    (home / '.task' / 'hooks' / 'on-add_gittw.py').write_text('#!/bin/sh\n')
    capsys.readouterr()
    mobilize.main(['check'])
    assert 'out of step with mobilize.hooks' in capsys.readouterr().out


def test_pretest_tests_the_chosen_hooks_only(station, home):
    (station / 'local.rc').write_text('gittw.device = t1\n')
    (station / '.taskrc').write_text((station / '.taskrc').read_text() + 'include ~/.task/local.rc\n')
    mobilize.main(['hooks', '--set', 'good'])
    rows = {r[0] for r in mobilize.hook_pretest()}
    assert 'on-add_good.sh' in rows and 'on-add_bad.sh' not in rows


# ── git identity and gittw's merge driver ─────────────────────────────────────

GITTW = Path.home() / 'dev' / 'gittw' / 'gittw.py'


def test_check_warns_when_this_station_cannot_commit(home, remote, monkeypatch, capsys):
    init('--data', remote())
    for k in ('GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'):
        monkeypatch.delenv(k)
    monkeypatch.setenv('EMAIL', '')
    capsys.readouterr()
    mobilize.main(['check'])
    assert 'no name/email for commits here' in capsys.readouterr().out


def test_init_without_an_identity_says_how_to_set_it(home, remote, monkeypatch, capsys):
    url = remote()
    for k in ('GIT_AUTHOR_NAME', 'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'):
        monkeypatch.delenv(k)
    monkeypatch.setenv('EMAIL', '')
    init('--data', url)
    out = capsys.readouterr().out
    assert 'you   git name' in out and 'config user.email' in out


@pytest.mark.skipif(not GITTW.exists(), reason='needs ~/dev/gittw')
def test_init_configures_gittws_merge_driver(home, remote, capsys):
    files = dict(SEED)
    files['scripts/gittw'] = GITTW.read_text()
    init('--data', remote(files))
    t = home / '.task'
    r = subprocess.run(['git', '-C', str(t), 'config', 'merge.twdata.driver'], capture_output=True, text=True)
    assert 'merge-data' in r.stdout
    assert 'pending.data merge=twdata' in (t / '.gitattributes').read_text()
    assert '.gitattributes' in sh('git', '-C', str(t), 'show', '--stat', '--format=', 'HEAD'), 'committed with the rest'


# ── android ───────────────────────────────────────────────────────────────────

HUAWEI = {'maker': 'HUAWEI', 'model': 'EML-L09', 'release': '10', 'emui': 'EmotionUI_10.0.0'}


def test_android_steps_for_a_huawei_on_android_10():
    steps = mobilize.android_steps(HUAWEI, {'com.termux'}, False)
    keys = [k for k, *_ in steps]
    assert keys == ['background', 'power', 'recents', 'widget', 'overlay', 'try'], 'no phantom killer before 12'
    _, title, lines, screens, _ = steps[0]
    assert 'App launch' in title and screens == [mobilize.HUAWEI_APP_LAUNCH, mobilize.APP_DETAILS]
    assert any('Manage all automatically" ON' in l for l in lines)
    assert 'Install Termux:Widget' in steps[3][2][0]
    assert steps[4][3] == [mobilize.OVERLAY] and steps[-1][4] is False


def test_android_steps_for_a_samsung_on_android_14():
    steps = mobilize.android_steps({'maker': 'samsung', 'model': 'x', 'release': '14', 'emui': ''},
                                   {'com.termux', 'com.termux.widget'}, True)
    assert [k for k, *_ in steps][:3] == ['background', 'phantom', 'power']
    assert any('Sleeping apps' in l for l in steps[0][2])
    assert 'is installed' in steps[4][2][0] and steps[-1][4] is True
    unknown = mobilize.android_steps(HUAWEI, None, False)
    assert 'is installed' in unknown[3][2][0], 'pm could not list: say nothing false'


def test_android_documents_step_only_with_nb_and_says_what_it_knows():
    assert 'documents' not in [k for k, *_ in mobilize.android_steps(HUAWEI, {'com.termux'}, False)]
    key, title, lines, screens, done = mobilize.android_steps(HUAWEI, {'com.termux'}, False, ['mobile'])[-1]
    assert key == 'documents' and done is False and screens == []
    assert any('Install Fossify Documents' in l for l in lines) and any('.nb/mobile' in l for l in lines)
    *_, lines, _, done = mobilize.documents_step({'org.fossify.documents.debug'}, [])
    assert done is None, 'the folder grant is the app\'s own: mobilize cannot see it'
    assert 'The fork is installed' in lines[0] and any(l.endswith('.nb → "Use this folder" → Allow. Termux shows up there by itself.') for l in lines)
    *_, lines, _, done = mobilize.documents_step({'org.fossify.documents'}, ['mobile'])
    assert 'Fossify Documents is installed' in lines[0] and not any('status above' in l for l in lines)
    *_, lines, _, done = mobilize.documents_step(None, ['mobile'])
    assert done is None and not any('installed' in l for l in lines), 'pm could not list: say nothing false'


def test_shared_notebooks_are_the_ones_with_a_remote(tmp_path):
    for name, remote in (('home', False), ('mobile', True), ('old', True)):
        d = tmp_path / name
        subprocess.run(['git', 'init', '-q', str(d)], check=True)
        if remote:
            subprocess.run(['git', '-C', str(d), 'remote', 'add', 'origin', 'git@x:y.git'], check=True)
    (tmp_path / 'old' / '.archived').write_text('')
    (tmp_path / 'plain').mkdir()
    assert mobilize.shared_notebooks(tmp_path) == ['mobile']
    assert mobilize.shared_notebooks(tmp_path / 'missing') == []


def _android_env(monkeypatch, am_output):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    monkeypatch.setattr(mobilize, 'android_info', lambda: HUAWEI)
    monkeypatch.setattr(mobilize, 'android_packages', lambda: {'com.termux', 'com.termux.widget'})
    monkeypatch.setattr(mobilize, 'web_up', lambda port=5000: False)
    monkeypatch.setattr(mobilize, 'station_notebooks', lambda: None)
    monkeypatch.setattr(mobilize.sys.stdin, 'isatty', lambda: True)
    calls = []
    def fake_run(argv, env=None, **kw):
        calls.append(argv)
        out = am_output(argv) if argv[:2] == ['am', 'start'] else ''
        return subprocess.CompletedProcess(argv, 0, out, '')
    monkeypatch.setattr(mobilize, 'run', fake_run)
    return calls


def test_android_walk_opens_each_screen_and_falls_back_when_one_is_missing(home, monkeypatch):
    def am(argv):
        if 'com.huawei.systemmanager/.startupmgr.ui.StartupNormalAppListActivity' in argv:
            return 'Error: Activity class {…} does not exist.'
        return 'Starting: Intent { … }'
    calls = _android_env(monkeypatch, am)
    answers = iter(['', '', '', '', '', '', '', ''])      # open the screen, then Enter, at each step
    out = []
    assert mobilize.android(out=out.append, ask=lambda prompt: next(answers)) == 0
    opened = [c[2:] for c in calls if c[:2] == ['am', 'start']]
    assert opened == [mobilize.HUAWEI_APP_LAUNCH, mobilize.APP_DETAILS, mobilize.OVERLAY]
    assert 'Android 10 (EmotionUI_10.0.0)' in out[0]


def test_android_walk_stops_on_q_and_list_asks_nothing(home, monkeypatch):
    calls = _android_env(monkeypatch, lambda argv: 'Starting')
    assert mobilize.android(out=lambda *a: None, ask=lambda prompt: 'q') == 0
    assert not [c for c in calls if c[:2] == ['am', 'start']]
    out = []
    assert mobilize.android(list_only=True, out=out.append,
                            ask=lambda prompt: pytest.fail('--list asked')) == 0
    assert any('Display over other apps' in l for l in out)


def test_android_off_termux_does_nothing(home, capsys):
    assert mobilize.android(ask=lambda prompt: pytest.fail('asked')) == 0
    assert 'Nothing to do here' in capsys.readouterr().out


# ── sshd ──────────────────────────────────────────────────────────────────────

def test_sshd_settings_and_the_check(home, remote, monkeypatch):
    init('--data', remote())
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    monkeypatch.setattr(mobilize, 'sshd_clash', lambda prefix=None: [])
    monkeypatch.setattr(mobilize.shutil, 'which', lambda name, *a, **k: '/x/' + name)
    real_run = mobilize.run
    conf = {'text': 'port 8022\npasswordauthentication yes\nkbdinteractiveauthentication no\n'}
    monkeypatch.setattr(mobilize, 'run', lambda argv, env=None, **kw: (
        subprocess.CompletedProcess(argv, 0, conf['text'], '') if argv[:2] == ['sshd', '-T']
        else real_run(argv, env, **kw)))
    assert mobilize.sshd_settings()['passwordauthentication'] == 'yes'
    rows = [r for r in mobilize.checks() if r[0] == 'sshd']
    assert rows == [('sshd', mobilize.WARN, rows[0][2])] and 'passwordauthentication yes' in rows[0][2]
    conf['text'] = 'passwordauthentication no\nkbdinteractiveauthentication no\n'
    assert [r for r in mobilize.checks() if r[0] == 'sshd'] == [('sshd', mobilize.OK, 'keys only')]


def test_sshd_clash_finds_a_hand_started_sshd_beside_the_service(tmp_path, monkeypatch):
    svc = tmp_path / 'var' / 'service' / 'sshd'
    (svc / 'supervise').mkdir(parents=True)
    (svc / 'supervise' / 'pid').write_text('10\n')
    monkeypatch.setattr(mobilize, 'run', lambda argv, env=None, **kw:
                        subprocess.CompletedProcess(argv, 0, '10\n11\n', ''))
    assert mobilize.sshd_clash(tmp_path) == ['11']
    (svc / 'down').write_text('')
    assert mobilize.sshd_clash(tmp_path) == [], 'service off (down file): a hand-started sshd is fine'
    assert mobilize.sshd_clash(tmp_path / 'nowhere') == []


def test_check_warns_when_the_running_server_lacks_termux_exec(home, remote, monkeypatch):
    init('--data', remote())
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    web = home / 'tw-web'
    web.mkdir()
    (web / 'app.py').write_text('')
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: web)
    monkeypatch.setattr(mobilize, 'web_up', lambda port=5000: True)
    monkeypatch.setattr(mobilize, 'sshd_settings', lambda: {})
    monkeypatch.setattr(mobilize, 'sshd_clash', lambda prefix=None: [])
    (home / '.shortcuts').mkdir()
    (home / '.shortcuts' / 'tw-web').write_text(mobilize.launcher_text(web, mobilize.web_python(web)))
    monkeypatch.setattr(mobilize, 'server_environ', lambda pidfile=None: {'PATH': '/usr/bin'})
    assert any(n == 'tw-web' and s == mobilize.WARN and 'LD_PRELOAD' in d for n, s, d in mobilize.checks())
    monkeypatch.setattr(mobilize, 'server_environ', lambda pidfile=None: {'LD_PRELOAD': '/p/lib.so'})
    assert not any('LD_PRELOAD' in d for n, s, d in mobilize.checks())


# ── tw-web comes from tw -I tw-web (0.8.2) ───────────────────────────────────

def _web_init(notes):
    init = mobilize.Init.__new__(mobilize.Init)
    init.dry, init.web, init.worst, init.out = False, True, mobilize.OK, lambda *a: None
    init.note = lambda status, step, detail: notes.append((status, detail))
    init.act = lambda step, detail, fn: (notes.append(('act', detail)), fn(), True)[2]
    return init


def test_step_web_runs_tw_install_tw_web(home, monkeypatch):
    web = home / '.local' / 'share' / 'tw-web'
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: web)
    tw = home / '.task' / 'scripts' / 'tw'
    tw.parent.mkdir(parents=True)
    log = home / 'tw.log'
    tw.write_text(f'#!/bin/sh\necho "$*" >> {log}\nmkdir -p {web} && touch {web}/app.py\n')
    tw.chmod(0o755)
    notes = []
    assert _web_init(notes).step_web()
    assert log.read_text() == '-I tw-web\n'
    assert ('act', f'tw -I tw-web (into {web})') in notes


def test_step_web_leaves_a_working_tw_web_alone(home, monkeypatch):
    web = home / 'dev' / 'tw-web'
    web.mkdir(parents=True)
    (web / 'app.py').write_text('')
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: web)
    monkeypatch.setattr(mobilize, 'run', lambda argv, **k: subprocess.CompletedProcess(argv, 0, '', ''))
    notes = []
    assert _web_init(notes).step_web()
    assert notes == [(mobilize.OK, f'{web} (its Python packages import)')]


def test_step_web_fails_when_tw_does(home, monkeypatch):
    monkeypatch.setattr(mobilize, 'web_dir', lambda s=None: home / 'nope')
    tw = home / '.task' / 'scripts' / 'tw'
    tw.parent.mkdir(parents=True)
    tw.write_text('#!/bin/sh\nexit 1\n')
    tw.chmod(0o755)
    with pytest.raises(SystemExit, match='tw -I tw-web failed'):
        _web_init([]).step_web()


# ── nb-plugin tw: required where tw2nb's hooks run, installed when missing (djp 2026-11-04) ──
# "When an nb-plugin (one we wrote) is found missing, just installing it is the right thing,
# perhaps with 'nb-plugin xyz is required, install it now? (Y/n)'". At a terminal it asks (Enter
# = yes); --yes installs without asking; with no terminal it never asks, it names the command.

def _plugin_station(home, tmp_path, monkeypatch, hook='on-exit_nbnotes.py', tasknotes=False):
    bin_ = tmp_path / 'bin'
    bin_.mkdir(exist_ok=True)
    log = tmp_path / 'nb-calls'
    (bin_ / 'nb').write_text('#!/bin/sh\n'
                             f'echo "$*" >> "{log}"\n'
                             'if [ "$1 $2" = "plugins install" ]; then\n'
                             '  mkdir -p "$HOME/.nb/.plugins" && echo "# tw" > "$HOME/.nb/.plugins/tw.nb-plugin"\n'
                             'fi\n')
    (bin_ / 'nb').chmod(0o755)
    monkeypatch.setenv('PATH', f"{bin_}:/usr/bin:/bin")
    (home / '.task' / 'hooks').mkdir(parents=True, exist_ok=True)
    if hook:
        h = home / '.task' / 'hooks' / hook
        h.write_text('#!/usr/bin/env python3\n')
        h.chmod(0o755)
    if tasknotes:
        (home / '.nb' / 'tasknotes' / '.git').mkdir(parents=True)
    notes = []
    init = _termux_init(notes)
    init.yes = False
    return init, notes, log, home / '.nb' / '.plugins' / 'tw.nb-plugin'


def test_nb_plugin_wanted_by_tw2nb_1_4s_on_exit_too(home, tmp_path, monkeypatch):
    """Until tw2nb 1.5.0 the nbnotes hook was tw2nb's on-exit; tw2nb 1.5's other hooks don't call nb tw."""
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch, hook='on-exit_tw2nb.py')
    init.interactive = lambda: False
    init.step_nb_plugins()
    assert notes[-1][0] == mobilize.YOU and 'the nbnotes hook' in notes[-1][1]


def _calls(log):
    return log.read_text().splitlines() if log.exists() else []


def test_nb_plugin_asked_for_at_a_terminal_enter_installs(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    init.interactive = lambda: True
    asked = []
    monkeypatch.setattr('builtins.input', lambda q='': asked.append(q) or '')
    assert init.step_nb_plugins()
    assert 'nb-plugin tw is required' in asked[0] and '[Y/n]' in asked[0]
    assert _calls(log) == [f'plugins install {mobilize.TW_NB_PLUGIN_URL}']
    assert plugin.is_file()


def test_nb_plugin_no_leaves_it_and_names_the_command(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    init.interactive = lambda: True
    monkeypatch.setattr('builtins.input', lambda q='': 'n')
    assert init.step_nb_plugins()
    assert _calls(log) == [] and not plugin.exists()
    assert notes[-1][0] == mobilize.YOU and f'nb plugins install {mobilize.TW_NB_PLUGIN_URL}' in notes[-1][1]


def test_nb_plugin_without_a_terminal_never_asks(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    init.interactive = lambda: False
    monkeypatch.setattr('builtins.input', lambda q='': pytest.fail('asked with no terminal'))
    assert init.step_nb_plugins()
    assert _calls(log) == [] and notes[-1][0] == mobilize.YOU


def test_nb_plugin_yes_installs_without_asking(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    init.yes, init.interactive = True, lambda: False
    monkeypatch.setattr('builtins.input', lambda q='': pytest.fail('--yes asked'))
    assert init.step_nb_plugins()
    assert plugin.is_file()


def test_nb_plugin_present_or_not_needed(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch, hook=False)
    assert init.step_nb_plugins() and _calls(log) == []          # nothing here calls nb tw
    assert notes[-1][0] == mobilize.SKIP
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch, hook=False, tasknotes=True)
    plugin.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / 'dev-tw.nb-plugin'
    target.write_text('# dev copy\n')
    plugin.symlink_to(target)                                      # yoga's: a link into the repo
    assert init.step_nb_plugins() and _calls(log) == []
    assert notes[-1][0] == mobilize.OK
    assert target.read_text() == '# dev copy\n'                    # never replaced


def test_nb_plugin_a_dangling_link_counts_as_missing(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    plugin.parent.mkdir(parents=True, exist_ok=True)
    plugin.symlink_to(tmp_path / 'gone')
    init.interactive = lambda: False
    assert init.step_nb_plugins()
    assert notes[-1][0] == mobilize.YOU and 'missing' in notes[-1][1]


# ── 0.10.4: the phone's copy of the plugin is brought up to date (djp 2026-11-05: s5's tw.nb-plugin
# was older than yoga's; tw never updates there, being the update station's job, and ~/.nb/.plugins
# isn't shared). An ordinary copy that differs is replaced, quietly; a link never is. ─────────────

def _plugin_there(home, text):
    plugin = home / '.nb' / '.plugins' / 'tw.nb-plugin'
    plugin.parent.mkdir(parents=True, exist_ok=True)
    plugin.write_text(text)
    plugin.chmod(0o755)
    return plugin


def test_nb_plugin_an_old_copy_is_updated(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    init.act = mobilize.Init.act.__get__(init)            # the real one: it records a note
    _plugin_there(home, '# tw old\n')
    monkeypatch.setattr(mobilize, 'fetch_bytes', lambda url, timeout=30: b'# tw new\n')
    assert init.step_nb_plugins()
    assert plugin.read_text() == '# tw new\n' and plugin.stat().st_mode & 0o111
    assert notes[-1][0] == mobilize.DONE and 'updated' in notes[-1][1]


def test_nb_plugin_a_current_copy_is_ok(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    _plugin_there(home, '# tw\n')
    monkeypatch.setattr(mobilize, 'fetch_bytes', lambda url, timeout=30: b'# tw\n')
    assert init.step_nb_plugins()
    assert notes[-1][0] == mobilize.OK and 'up to date' in notes[-1][1]


def test_nb_plugin_offline_keeps_the_copy(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    _plugin_there(home, '# tw old\n')

    def offline(url, timeout=30):
        raise OSError('network is unreachable')
    monkeypatch.setattr(mobilize, 'fetch_bytes', offline)
    assert init.step_nb_plugins()
    assert plugin.read_text() == '# tw old\n'
    assert notes[-1][0] == mobilize.OK and "couldn't check" in notes[-1][1]


def test_nb_plugin_dry_run_only_says(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    _plugin_there(home, '# tw old\n')
    init.act = mobilize.Init.act.__get__(init)            # the real one honours --dry-run
    init.dry = True
    monkeypatch.setattr(mobilize, 'fetch_bytes', lambda url, timeout=30: b'# tw new\n')
    assert init.step_nb_plugins()
    assert plugin.read_text() == '# tw old\n' and notes[-1][0] == mobilize.WOULD


def test_nb_plugin_a_link_is_never_fetched(home, tmp_path, monkeypatch):
    init, notes, log, plugin = _plugin_station(home, tmp_path, monkeypatch)
    plugin.parent.mkdir(parents=True, exist_ok=True)
    dev = tmp_path / 'dev-tw.nb-plugin'
    dev.write_text('# dev\n')
    plugin.symlink_to(dev)
    monkeypatch.setattr(mobilize, 'fetch_bytes', lambda url, timeout=30: pytest.fail('fetched for a link'))
    assert init.step_nb_plugins()
    assert dev.read_text() == '# dev\n' and notes[-1][0] == mobilize.OK


# ── 0.10.5: any 2.x from 2.6 on is supported (yoga runs 2.7-dev since 2026-12-22) ──

@pytest.mark.parametrize('v,ok', [('2.6.0', True), ('2.6.3', True), ('2.6.4-dev', True), ('2.7.0-dev', True),
                                  ('2.10.0', True), ('2.5.3', False), ('3.4.1', False), ('', False), (None, False)])
def test_supported_versions(v, ok):
    assert mobilize.supported(v) is ok


def test_check_takes_2_7_and_warns_about_3(home, monkeypatch):
    monkeypatch.setattr(mobilize, 'task_version', lambda: '2.7.0-dev')
    assert ('task', mobilize.OK, '2.7.0-dev') in mobilize.checks()
    monkeypatch.setattr(mobilize, 'task_version', lambda: '3.4.1')
    assert [s for n, s, _ in mobilize.checks() if n == 'task'] == [mobilize.WARN]


@pytest.fixture
def t_quick(tmp_path):
    """t-quick against a stand-in Termux and the real t; run(taps...) gives the rows each sheet showed."""
    real_t = Path(__file__).resolve().parents[2] / 't' / 't'
    if not real_t.exists():
        pytest.skip('needs ~/dev/t beside this repo')
    home, bin_ = tmp_path / 'h', tmp_path / 'b'
    for d in (home / '.task/scripts', home / '.task/config', home / '.shortcuts/icons', bin_):
        d.mkdir(parents=True)
    shutil.copy(real_t, home / '.task/scripts/t')
    (home / '.task/config/timelog.rc').write_text(
        f'timelog.file = {home}/x.timeclock\ntimelog.timedot_file = {home}/x.timedot\n'
        'timelog.dot-alias.dog = home:dog-walk 20m\ntimelog.dot-alias.read = leisure:reading\n')
    for state in ('in', 'out', 'dots'):
        (home / f'.shortcuts/icons/.t-quick-{state}.png').write_text(state)
    # a tap is the row that contains it, a text answer starts with '=', None is Back
    (bin_ / 'termux-dialog').write_text(f'''#!{sys.executable}
import json, pathlib, sys
q = pathlib.Path({str(home)!r}) / 'taps'
taps = json.loads(q.read_text())
tap = taps.pop(0)
q.write_text(json.dumps(taps))
rows = sys.argv[sys.argv.index('-v') + 1].split(',') if '-v' in sys.argv else []
with open(q.parent / 'shown', 'a') as f:
    f.write(json.dumps(rows or sys.argv[1:]) + '\\n')
if tap is None:
    print(json.dumps({{'code': -2, 'text': ''}}))
elif tap.startswith('='):
    print(json.dumps({{'code': -1, 'text': tap[1:]}}))
else:
    i = next(i for i, r in enumerate(rows) if tap in r)
    print(json.dumps({{'code': 0, 'text': rows[i], 'index': i}}))
''')
    for name in ('termux-toast', 'termux-notification', 'termux-notification-remove', 'am'):
        (bin_ / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {home}/calls\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    (bin_ / 'bash').symlink_to(shutil.which('bash'))
    (bin_ / 'python3').symlink_to(sys.executable)
    script = tmp_path / 't-quick'
    script.write_text(mobilize.T_QUICK_TEXT)

    def run(*taps, arg=''):
        (home / 'taps').write_text(json.dumps(taps))
        for f in ('shown', 'calls'):
            (home / f).write_text('')
        env = {k: v for k, v in os.environ.items() if k != 'TIMELOG'}
        r = subprocess.run(['bash', str(script), *([arg] if arg else [])], capture_output=True, text=True,
                           timeout=30, env={**env, 'HOME': str(home), 'T_QUICK_BIN': str(bin_)})
        assert r.stderr == '' and json.loads((home / 'taps').read_text()) == [], r.stderr
        run.calls = (home / 'calls').read_text()
        return [json.loads(line) for line in (home / 'shown').read_text().splitlines()]
    run.home = home
    run.read = lambda name: (home / name).read_text() if (home / name).exists() else ''
    return run


def test_t_quick_clock(t_quick):
    rows, _ = t_quick('Other account', '=work:kim deck')
    assert rows[0].startswith('🔴 t   OUT') and rows[1] == '•  dots   0m today'
    assert re.search(r'^i \S+ \S+ work:kim  +deck', t_quick.read('x.timeclock'), re.M)
    assert t_quick.read('.shortcuts/icons/t-quick.png') == 'in'
    assert 'ACTION_REFRESH_WIDGET' in t_quick.calls and 'IN  work:kim' in t_quick.calls

    rows, _ = t_quick('→ Other', '=work:jones')
    assert rows[0] == '🟢 t   IN  work:kim  0h00m' and rows[2:5] == ['Clock out', 'Clock out with a note...', 'Comment...']
    rows, = t_quick('→ work:kim')
    assert '→ work:jones' not in rows
    t_quick('🟢', 'Comment', '=hinges')
    assert 'hinges' in t_quick.read('x.timeclock')
    t_quick('with a note', '=all done')
    assert re.search(r'^o .*all done', t_quick.read('x.timeclock'), re.M)
    assert t_quick.read('.shortcuts/icons/t-quick.png') == 'out'

    rows, = t_quick('work:jones')
    assert rows[2:] == ['work:kim', 'work:jones', 'Other account...']
    t_quick('Clock out')
    before = t_quick.read('x.timeclock')
    assert before.count('\ni ') + before.startswith('i ') == before.count('\no ')
    t_quick(None)
    assert t_quick.read('x.timeclock') == before


def test_t_quick_dots(t_quick):
    t_quick('Other account', '=work:kim')
    clock = t_quick.read('x.timeclock')
    _, rows = t_quick('dots', 'dog')
    assert rows == ['•  dots   0m today', '🟢 t   IN  work:kim  0h00m', 'dog   20m   (home:dog-walk)',
                    'read   ...   (leisure:reading)', 'Other...']
    t_quick('read', '=soon', '=1.5 h', arg='.')
    t_quick('Other', '=home:smoke . on the porch, twice', arg='.')
    t_quick('Other', '=dog with rex', arg='.')
    t_quick('Other', '=home:sundries', '=..', arg='.')
    t_quick('home:smoke   .', arg='.')
    dots = [line for line in t_quick.read('x.timedot').splitlines() if line][1:]
    assert dots == ['home:dog-walk  20m', 'leisure:reading  1.5h', 'home:smoke  .    ; on the porch, twice',
                    'home:dog-walk  20m    ; with rex', 'home:sundries  ..', 'home:smoke  .']
    rows, _ = t_quick('🟢', None, arg='.')
    assert rows[0] == '•  dots   3h10m today'
    assert rows[4:] == ['home:smoke   .', 'home:sundries   ..', 'leisure:reading   1.5h', 'Other...']
    assert t_quick.read('x.timeclock') == clock, 'the clock keeps running'
    if shutil.which('hledger'):
        r = subprocess.run(['hledger', '-f', str(t_quick.home / 'x.timedot'), 'bal', '-N'], capture_output=True, text=True)
        assert r.returncode == 0 and 'home:sundries' in r.stdout


def test_init_updates_the_t_quick_it_once_wrote(home, tmp_path, monkeypatch):
    monkeypatch.setenv('TERMUX_VERSION', '0.118')
    old = '#!/bin/sh\n# an older t-quick\n'
    monkeypatch.setitem(mobilize.OLD_SCRIPTS, 't-quick', {hashlib.sha256(old.encode()).hexdigest()})
    for path, text in (('.task/scripts/t', ''), ('.shortcuts/tasks/t-quick', old)):
        (home / path).parent.mkdir(parents=True, exist_ok=True)
        (home / path).write_text(text)
    assert _termux_init([]).step_t_quick()
    assert (home / '.shortcuts/tasks/t-quick').read_text() == mobilize.T_QUICK_TEXT


def test_t_quick_opens_on_the_side_it_was_left_on(t_quick):
    icon = lambda: t_quick.read('.shortcuts/icons/t-quick.png')
    t_quick('Other account', '=work:kim')
    assert icon() == 'in' and t_quick.calls.count('t-quick clock') == 2, "the notification's buttons are the clock's"
    t_quick('dots', None)
    assert icon() == 'dots', 'flipping is enough, nothing need be logged'
    rows, = t_quick('dog')
    assert rows[0].startswith('•  dots') and icon() == 'dots'
    t_quick(arg='out')
    assert re.search(r'^o ', t_quick.read('x.timeclock'), re.M) and icon() == 'dots', "clocking out doesn't flip it"
    rows, _ = t_quick('🔴', None)
    assert icon() == 'out'
    rows, = t_quick(None)
    assert rows[0].startswith('🔴 t   OUT')


def test_init_puts_the_fleets_man_pages_on_manpath_once(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('TW_TASK_DIR', str(tmp_path / '.task'))
    monkeypatch.delenv('MANPATH', raising=False)
    bashrc = tmp_path / '.bashrc'
    bashrc.write_text('# export MANPATH="$MANPATH:$HOME/.task/docs/man"\n')
    init = _termux_init([])
    assert not mobilize.man_finds_fleet(), 'a commented line is not one'
    assert init.step_manpath() and init.step_manpath()
    assert bashrc.read_text().count('\nexport MANPATH="$MANPATH:$HOME/.task/docs/man"\n') == 1
    r = subprocess.run(['bash', '-c', '. ~/.bashrc; echo "$MANPATH"'], capture_output=True, text=True)
    assert r.stdout == f':{tmp_path}/.task/docs/man\n', 'the leading colon keeps the system folders'

    bashrc.unlink()
    assert not mobilize.man_finds_fleet()
    monkeypatch.setenv('MANPATH', f':{tmp_path}/.task/docs/man')
    assert mobilize.man_finds_fleet(), 'set somewhere else, e.g. ~/.profile'


@pytest.mark.parametrize('mark', ['', '#'])
def test_init_leaves_the_include_to_tws_apps_rc(home, remote, capsys, mark):
    url = remote()
    init('--data', url)
    config = home / '.task' / 'config'
    line = 'include ~/.task/config/mobilize.rc\n'
    (config / 'included.rc').write_text((config / 'included.rc').read_text().replace(line, ''))
    (config / 'apps.rc').write_text('# Written by tw\n' + mark + line)
    init('--data', url)
    assert 'mobilize.rc' not in (config / 'included.rc').read_text()
