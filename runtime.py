"""File-only diagnostics and a terminal table that updates in place."""
import logging
import shutil
import subprocess
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout


class LoggedOutput:
    def __init__(self, logger, level):
        self.logger, self.level, self.pending = logger, level, ''

    def write(self, text):
        self.pending += text
        while '\n' in self.pending:
            line, self.pending = self.pending.split('\n', 1)
            if line:
                self.logger.log(self.level, line)
        return len(text)

    def flush(self):
        if self.pending:
            self.logger.log(self.level, self.pending)
            self.pending = ''


@contextmanager
def file_logging(run_dir):
    started_at = time.time()
    run_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    old_handlers, old_level = root.handlers[:], root.level
    handler = logging.FileHandler(run_dir / 'run.log')
    formatter = logging.Formatter('%(asctime)sZ %(levelname)s %(name)s: %(message)s')
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    root.handlers = [handler]
    root.setLevel(logging.DEBUG)
    logging.captureWarnings(True)
    stdout = LoggedOutput(logging.getLogger('stdout'), logging.INFO)
    stderr = LoggedOutput(logging.getLogger('stderr'), logging.ERROR)
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            yield
    finally:
        stdout.flush()
        stderr.flush()
        try:
            with (run_dir / 'bluetooth-service.log').open('w') as service_log:
                subprocess.run(['journalctl', '--unit=bluetooth', '--since', f'@{int(started_at)}',
                                '--no-pager'], stdout=service_log, stderr=subprocess.STDOUT,
                               timeout=5, check=False)
        except Exception:
            logging.exception('Could not save Bluetooth service log')
        logging.captureWarnings(False)
        root.handlers = old_handlers
        root.setLevel(old_level)
        handler.close()


class TerminalTable:
    def __init__(self, stream):
        self.stream, self.previous = stream, None
        self.tty = stream.isatty()

    def render(self, statuses, final=False):
        if not self.tty and not final:
            return
        columns = shutil.get_terminal_size((120, 24)).columns
        widths = (3, 12, 13, 10, 10, max(8, columns - 64))
        def line(cells):
            return ' | '.join(str(cell)[:width].ljust(width)
                              for cell, width in zip(cells, widths))[:max(1, columns - 1)]
        rows = []
        for s in statuses:
            connection = (f'ok ({s.connect_try})' if s.done or s.connected or s.connection_succeeded else
                          f'try {s.connect_try}' if s.state == 'connecting' else
                          f'failed ({s.connect_try})' if s.connect_try else '-')
            rows.append(line((s.device_id,
                              ('cached' if not s.finding_try else f'found({s.finding_try})') if s.found else f'try {s.finding_try}',
                              connection, s.received_total or '-',
                              'not merged' if s.state == 'unmatched' else
                              'done' if s.saved or s.done else 'writing' if s.writing else '-',
                              s.state if s.state == 'unmatched' else 'done' if s.done else s.state)))
        if self.previous is None:
            header = line(('ID', 'FIND', 'CONNECT', 'RX(total)', 'WRITE', 'STATE'))
            self.stream.write(('\x1b[?25l' if self.tty else '') + header + '\n'
                              + '-' * len(header) + '\n' + '\n'.join(rows) + '\n')
        elif self.tty:
            for i, row in enumerate(rows):
                if row != self.previous[i]:
                    distance = len(rows) - i
                    self.stream.write(f'\x1b[{distance}F\x1b[2K{row}\x1b[{distance}E')
        self.previous = rows
        self.stream.flush()

    def close(self):
        if self.tty:
            self.stream.write('\x1b[?25h')
            self.stream.flush()
