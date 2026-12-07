#!/usr/bin/env python3
"""
merge-agents-md.py — Merge project-specific sections into seeded AGENTS.md

Usage:
  python3 merge-agents-md.py <old-file> < new-template.md

Reads the old AGENTS.md, identifies any H2+ sections that aren't part of the
standard template (plus customized Commands and Project Notes content), and
injects them into the new template content after '## Project Notes'.

Exit code: 0 if merge succeeded (content on stdout), 1 if no merge needed.
"""

import os
import re
import sys

# Template H2 sections — anything outside these is project-specific
TEMPLATE_H2 = {
    'Quick Reference', 'Quick Start', 'Conventions',
    'Architecture', 'Project Rules',
    'Relationship to SOUL.md', 'Agent Notes',
}


def parse_sections(text):
    """Parse markdown into list of (level, heading, body) tuples."""
    sections = []
    pattern = re.compile(r'^(#{2,})\s+(.+)$', re.MULTILINE)
    last_pos = 0
    last_heading = '__preamble__'
    last_level = 0

    for m in pattern.finditer(text):
        if last_heading != '__preamble__' or last_pos > 0:
            sections.append((last_level, last_heading, text[last_pos:m.start()]))
        last_level = len(m.group(1))
        last_heading = m.group(2).strip()
        last_pos = m.end()  # body starts after heading line

    sections.append((last_level, last_heading, text[last_pos:]))
    return sections


def is_default_commands(body):
    """Check if Commands section has default template content."""
    return './run up' in body


def is_default_notes(body):
    """Check if Project Notes section is the default placeholder."""
    stripped = body.strip().rstrip('*(').strip()
    if not stripped:
        return True
    placeholder = 'Add project-specific conventions, architecture, dev setup'
    return placeholder in stripped


_COMMENT = re.compile(r'<!--.*?-->', re.S)
KEPT_SUFFIX = ' (project — kept on re-seed)'


def _norm(body):
    """Body text with HTML comments removed and whitespace collapsed."""
    return ' '.join(_COMMENT.sub('', body).split())


def _replace_section_body(text, heading, body):
    """Replace the body of the first `## <heading>` section in text (up to the next H2)."""
    m = re.search(r'^## ' + re.escape(heading) + r'[ \t]*$', text, re.M)
    if not m:
        return text
    nxt = text.find('\n## ', m.end())
    end = len(text) if nxt < 0 else nxt
    return text[:m.end()] + '\n\n' + body.strip('\n') + '\n' + text[end:]


def template_history_bodies(template_rel='docs/templates/AGENTS.seed.md'):
    """Normalised H2 bodies of EVERY committed version of the seed template, keyed by heading.

    A repo seeded from an older template carries the fleet's old text, not project content:
    re-seed must replace it rather than keep it as "project" (ADV-11598-75). Read from the fleet
    checkout this script lives in; any git failure returns {} (only the current template is
    then known, which keeps more content rather than less)."""
    import subprocess
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))
    known = {}
    try:
        revs = subprocess.run(['git', '-C', repo, 'log', '--format=%H', '--', template_rel],
                              capture_output=True, text=True, timeout=20, check=True).stdout.split()
        for rev in revs:
            text = subprocess.run(['git', '-C', repo, 'show', f'{rev}:{template_rel}'],
                                  capture_output=True, text=True, timeout=20).stdout
            for lvl, h, b in parse_sections(text):
                if lvl == 2:
                    known.setdefault(h.split(' —')[0].strip(), set()).add(_norm(b))
    except Exception:
        return {}
    return known


def merge(old_path, new_content, known_bodies=None):
    """Merge project-specific content from old file into new template.

    known_bodies: {heading: {normalised body, ...}} of past template versions."""
    with open(old_path) as f:
        old_text = f.read()

    old_sections = parse_sections(old_text)
    # Every level-2 heading the template itself carries is template-owned, so a section the
    # template added later (Scope, Excellence, Core Rules, ...) is never re-appended as a
    # "custom" duplicate on re-seed. The static set stays as the floor for older templates.
    template_h2 = TEMPLATE_H2 | {
        h.split(' —')[0].strip()
        for lvl, h, _ in parse_sections(new_content) if lvl == 2
    }
    # Template body per heading. A section whose template body is a placeholder (contains an
    # HTML comment: Quick Start, Conventions, Architecture, Project Rules) is PROJECT-owned —
    # the repo's own filled-in body wins. Any other template section is FLEET-owned — the
    # template text wins, and a repo body that differs is kept under a renamed heading instead
    # of being dropped (ADV-11598-59; re-seed used to discard both silently).
    template_bodies = {}
    template_full_heading = {}
    for lvl, h, b in parse_sections(new_content):
        if lvl == 2:
            hc = h.split(' —')[0].strip()
            template_bodies.setdefault(hc, b)
            template_full_heading.setdefault(hc, h)
    custom_sections = []
    project_bodies = {}
    commands_content = None
    project_notes_content = None

    for level, heading, body in old_sections:
        heading_clean = heading.split(' —')[0].strip()

        if heading_clean in template_h2:
            if heading_clean == 'Commands' and body.strip():
                cmds = body.strip()
                if not is_default_commands(cmds):
                    commands_content = cmds
            elif heading_clean == 'Project Notes' and body.strip():
                notes = body.strip()
                if not is_default_notes(notes):
                    project_notes_content = notes
            elif heading_clean in template_bodies and _norm(body) and \
                    _norm(body) != _norm(template_bodies[heading_clean]) and \
                    _norm(body) not in (known_bodies or {}).get(heading_clean, ()):
                if '<!--' in template_bodies[heading_clean]:
                    project_bodies[template_full_heading[heading_clean]] = body
                else:
                    marker = '#' * level
                    custom_sections.append(f'\n\n{marker} {heading_clean}{KEPT_SUFFIX}{body}')
        elif heading_clean != '__preamble__':
            # Custom section — preserve it
            marker = '#' * level
            custom_sections.append(f'\n\n{marker} {heading}{body}')

    for full_heading, body in project_bodies.items():
        new_content = _replace_section_body(new_content, full_heading, body)

    # Check if there's anything to inject
    if not any([project_notes_content, commands_content, custom_sections]):
        # project-owned bodies alone still change the output
        return new_content if project_bodies else None

    # Find '## Project Notes' in the new content
    notes_marker = '## Project Notes'
    notes_pos = new_content.find(notes_marker)
    if notes_pos < 0:
        # No Project Notes section — append at end
        notes_end = len(new_content.rstrip()) + 1
    else:
        # Find end of Project Notes section
        after_notes = new_content[notes_pos + len(notes_marker):]
        next_h2 = after_notes.find('\n## ')
        if next_h2 >= 0:
            notes_end = notes_pos + len(notes_marker) + next_h2
        else:
            notes_end = len(new_content)

    # Build injection block
    injection_parts = []
    if project_notes_content:
        injection_parts.append(project_notes_content)
    if commands_content:
        injection_parts.append(f'\n\n## Custom Commands\n\n{commands_content}')
    if custom_sections:
        injection_parts.extend(cs.strip() for cs in custom_sections)

    injection = '\n\n'.join(injection_parts)
    if not injection:
        return None

    merged = new_content[:notes_end] + '\n\n' + injection + new_content[notes_end:]
    return merged


def main():
    if len(sys.argv) < 2:
        print("Usage: merge-agents-md.py <old-file>", file=sys.stderr)
        print("New template content on stdin.", file=sys.stderr)
        sys.exit(1)

    old_path = sys.argv[1]
    new_content = sys.stdin.read()

    result = merge(old_path, new_content, template_history_bodies())
    if result is None:
        sys.exit(0)  # No merge needed — caller should use template as-is

    sys.stdout.write(result)


if __name__ == '__main__':
    main()
