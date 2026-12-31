"""Build a separate English installation from a clean PracticeBot release.

Use Python 3.13. No network, external translation service or credentials.
Only static literals are replaced. Runtime data and user input are never translated.
"""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
LOCALE = ROOT / 'localization'
LETTERS = re.compile('[А-ЯЁа-яё]')
FIELDS = re.compile(r'\{[^{}]*\}|%[sdHmMY]|%\.0f')


def localize(source: str, catalog: dict[str, str], used: set[str], name: str) -> str:
    # Patch whole literal expressions, including adjacent strings and formatted
    # strings. Python AST columns are UTF-8 byte offsets. Never touch a name,
    # variable, callback format field or text supplied by a practitioner.
    tree = ast.parse(source, filename=name)
    chunks = source.encode('utf-8').splitlines(keepends=True)
    offsets = [0]
    for chunk in chunks:
        offsets.append(offsets[-1] + len(chunk))
    patches = []

    def visit(node):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return  # Keep original developer documentation.
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {
            'debug','info','warning','error','exception','critical','log'
        }:
            return  # Keep diagnostic logs searchable against the source.
        if isinstance(node, (ast.JoinedStr, ast.Constant)):
            literals = [lit for lit in ast.walk(node) if isinstance(lit, ast.Constant)
                        and isinstance(lit.value, str) and (LETTERS.search(lit.value)
                            or '«' in lit.value or '»' in lit.value)]
            if not literals:
                return
            for lit in literals:
                original = lit.value
                if not LETTERS.search(original):
                    lit.value = original.replace('«', '“').replace('»', '”')
                    continue
                if original not in catalog:
                    raise ValueError(f'Missing English text in {name} at {lit.lineno}: {original!r}')
                translated = catalog[original]
                if (not translated.strip() or LETTERS.search(translated)
                        or sorted(FIELDS.findall(original)) != sorted(FIELDS.findall(translated))):
                    raise ValueError(f'Invalid English entry in {name} at {lit.lineno}: {original!r}')
                used.add(original)
                lit.value = translated.replace('«', '“').replace('»', '”')
            # English reminder labels place "before" after the interval.
            if (isinstance(node, ast.JoinedStr) and len(node.values) == 3
                    and isinstance(node.values[0], ast.Constant)
                    and node.values[0].value in {'Before', 'before'}
                    and isinstance(node.values[1], ast.FormattedValue)
                    and isinstance(node.values[2], ast.Constant)
                    and node.values[2].value == ' h'):
                prefix, hours, unit = node.values
                unit.value += ' ' + prefix.value.lower()
                node.values = [hours, unit]
            start = offsets[node.lineno-1] + node.col_offset
            end = offsets[node.end_lineno-1] + node.end_col_offset
            patches.append((start, end, ast.unparse(node).encode('utf-8')))
            return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    raw = b''.join(chunks)
    cursor = len(raw)
    for start, end, new in sorted(patches, reverse=True):
        if not 0 <= start < end <= cursor:
            raise ValueError(f'Invalid translation offsets in {name}')
        raw = raw[:start] + new + raw[end:]
        cursor = start
    result = raw.decode('utf-8')
    # Validate the entire generated program against the localized syntax tree.
    out = ast.parse(result, filename=name)
    if ast.dump(out) != ast.dump(tree):
        raise ValueError(f'Translation changed code structure in {name}')
    compile(out, name, 'exec')
    return result


def build(dest: Path):
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError('Run this builder with Python 3.13.')
    if dest.exists() or dest.is_symlink():
        raise FileExistsError('Choose a new output directory.')
    catalog = json.loads((LOCALE / 'en.json').read_text(encoding='utf-8'))
    used = set()
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        out = Path(tmp) / 'PracticeBot'
        out.mkdir()
        paths = json.loads((LOCALE / 'sources.json').read_text(encoding='utf-8'))
        for relative in paths:
            if (not re.fullmatch(r'(?:appointment_bot/(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.py|prepare\.py)', relative)
                    or not (ROOT / relative).resolve().is_relative_to(ROOT)):
                raise ValueError(f'Unexpected path: {relative}')
            source = (ROOT / relative).read_text(encoding='utf-8')
            localized = localize(source, catalog, used, relative)
            target = out / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(localized, encoding='utf-8', newline='\n')
        if used != set(catalog):
            raise ValueError(f'{len(set(catalog) - used)} unused translations')
        for filename in (
            'appointment_bot/migrations/script.py.mako', 'requirements.txt', 'constraints.txt',
            'requirements-dev.txt', 'Dockerfile', 'compose.yaml', '.dockerignore', '.gitignore',
            'LICENSE.md', 'SECURITY.md', 'SETUP.md', 'README.md', 'README.ru.md', 'SETUP.ru.md',
            'docs/index.html', 'docs/demo.js', 'docs/main.css', 'docs/mark.svg',
            'docs/booking-en.svg', 'docs/booking-ru.svg', 'pytest.ini',
            'deploy/test_support/sitecustomize.py', 'deploy/test_support/test_fence.py',
            'tests/conftest.py'
        ):
            to = out / filename
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / filename, to)
        for filename, target in (
            ('practice.en.toml', 'practice.example.toml'), ('start.en.txt', '00-START.txt'),
            ('instructions.en.md', 'AGENTS.md'), ('checks.en.py', 'tests/test_english.py')
        ):
            (out / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(LOCALE / filename, out / target)
        # Reuse the offline adapters and the entire recurring appointment suite.
        for name in ('scenario_support.py', 'test_recurring_scenarios.py', 'test_menu_scenarios.py',
                     'test_preflight.py', 'test_practice_setup.py'):
            test = (ROOT / 'tests' / name).read_text(encoding='utf-8')
            if name == 'test_menu_scenarios.py':
                test = test.split('\n@pytest.mark.asyncio', 1)[0].rstrip() + '\n'
                name = 'telegram_fixture.py'
            test = (test.replace('Клиент записан (', 'Client booked (')
                    .replace('Тестовый клиент', 'Test client')
                    .replace('✅ Созданы регулярные записи:', '✅ Recurring appointments booked:')
                    .replace('rclone не найден', 'rclone not found')
                    .replace('укажите имя', 'enter a name')
                    .replace('Перед первой встречей', 'Before your first session')
                    .replace('Telegram-канал', 'Telegram channel'))
            # The profile test intentionally keeps Cyrillic user-entered values.
            if name != 'test_practice_setup.py' and LETTERS.search(test):
                raise ValueError(f'Untranslated test fixture in {name}')
            (out / 'tests' / name).write_text(test, encoding='utf-8', newline='\n')
        out.rename(dest)
    print(f'English edition ready. {len(used)} localized literals in {len(paths)} source files.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path, help='New directory for a separate English installation')
    build(parser.parse_args().output.absolute())
