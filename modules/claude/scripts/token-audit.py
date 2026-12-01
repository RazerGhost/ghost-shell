"""Where did the tokens go? A read-only pass over Claude Code's transcripts.

Reads ~/.claude/projects/**/*.jsonl and reports:
- context tokens processed, and how much of it was the cache re-sending earlier context;
- the sessions that cost most, and how much came from sessions that grew past 350k;
- tool results by tool and by shell command, both when they arrive and as re-read in later requests;
- what started each turn: your message, a background-task notification or a side-session note.

Tokens from text are estimated at 3.5 characters per token, so read the numbers as proportions.

Usage: python -I token-audit.py [--since YYYY-MM-DD] [--project NAME] [--json OUT] [--root DIR]
"""
import argparse, json, os, re, sys, collections, datetime

ap = argparse.ArgumentParser(description='Where did the tokens go?')
ap.add_argument('--since', default=(datetime.date.today() - datetime.timedelta(days=7)).isoformat())
ap.add_argument('--project', default='', help='only project folders whose name contains this')
ap.add_argument('--json', default='', help='also write the full result here')
ap.add_argument('--root', default=os.path.join(os.path.expanduser('~'), '.claude', 'projects'))
args = ap.parse_args()
root, since, name_filter, out = args.root, args.since, args.project, args.json
since_ts = datetime.datetime.fromisoformat(since).timestamp()
CHARS_PER_TOKEN = 3.5

def files():
    for d in os.listdir(root):
        if name_filter.lower() not in d.lower():
            continue
        for dp, _, fns in os.walk(os.path.join(root, d)):
            for fn in fns:
                p = os.path.join(dp, fn)
                if fn.endswith('.jsonl') and os.path.getmtime(p) >= since_ts:
                    yield p

def text_len(content):
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        n = 0
        for b in content:
            if isinstance(b, dict):
                if b.get('type') == 'text':
                    n += len(b.get('text', ''))
                elif b.get('type') == 'image':
                    n += 6000  # rough: an image costs on the order of 1.5k tokens
                else:
                    n += len(json.dumps(b))
        return n
    return len(json.dumps(content)) if content is not None else 0

def command_key(cmd):
    cmd = cmd.strip()
    cmd = re.sub(r'^(cd\s+("[^"]*"|\S+)\s*(&&|;)\s*)+', '', cmd)
    cmd = re.sub(r'^([A-Z_]+=\S+\s+)+', '', cmd)
    words = cmd.split()
    if not words:
        return '(empty)'
    w0 = os.path.basename(words[0].strip('"'))
    if w0 in ('pnpm', 'npm', 'npx', 'git', 'gh', 'node', 'python', 'cargo'):
        rest = [w for w in words[1:] if not w.startswith('-')][:2]
        if w0 == 'pnpm' and rest and rest[0] in ('--filter', '-C'):
            rest = rest[2:3]
        return ' '.join([w0] + rest[:2 if w0 in ('gh', 'pnpm') else 1])
    if w0 == 'bash' and len(words) > 1:
        return 'bash ' + os.path.basename(words[1].strip('"'))
    return w0

tool_chars = collections.Counter()      # tool result size by tool
tool_carried = collections.Counter()    # size x later requests in the same file (re-read cost)
tool_calls = collections.Counter()
cmd_chars = collections.Counter()
cmd_carried = collections.Counter()
cmd_calls = collections.Counter()
sessions = []
trigger_tokens = collections.Counter()  # context tokens processed per kind of turn start
trigger_turns = collections.Counter()

def classify_user(content):
    t = content if isinstance(content, str) else ' '.join(
        b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
    if not t.strip():
        return None
    if 'finished a turn' in t or 'side-sessions-event' in t:
        return 'side-session note'
    if '<task-notification>' in t:
        return 'task notification'
    if 'agent-message' in t or 'Subagent hand-back' in t:
        return 'subagent report'
    if 'Tool loaded' in t or 'tool-loaded' in t:
        return 'tool loaded'
    if 'hasn\'t heard from you' in t:
        return 'nudge'
    if t.lstrip().startswith('<system-reminder>') and 'reply 1' not in t and len(re.sub(r'<system-reminder>.*?</system-reminder>', '', t, flags=re.S).strip()) == 0:
        return 'system only'
    return 'user message'

for path in files():
    is_sub = os.sep + 'subagents' + os.sep in path or 'agent-' in os.path.basename(path)
    events = []  # (kind, payload)
    seen_req = set()
    pending = {}  # tool_use_id -> (tool, cmdkey)
    with open(path, encoding='utf-8', errors='replace') as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except Exception:
                continue
            t = d.get('type')
            m = d.get('message') if isinstance(d.get('message'), dict) else {}
            if t == 'system' and d.get('subtype') == 'compact_boundary':
                events.append(('compact', None))
            if t == 'assistant':
                rid = d.get('requestId') or m.get('id')
                u = m.get('usage') or {}
                if rid and rid not in seen_req and u:
                    seen_req.add(rid)
                    ctx = u.get('input_tokens', 0) + u.get('cache_creation_input_tokens', 0) + u.get('cache_read_input_tokens', 0)
                    events.append(('req', (ctx, u.get('output_tokens', 0), u.get('cache_read_input_tokens', 0), m.get('model', ''))))
                for b in m.get('content') or []:
                    if isinstance(b, dict) and b.get('type') == 'tool_use':
                        name = b.get('name', '?')
                        inp = b.get('input') or {}
                        key = None
                        if name in ('Bash', 'PowerShell'):
                            key = command_key(str(inp.get('command', '')))
                        pending[b.get('id')] = (name, key)
            if t == 'user':
                c = m.get('content')
                if isinstance(c, list) and any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in c):
                    for b in c:
                        if isinstance(b, dict) and b.get('type') == 'tool_result':
                            name, key = pending.get(b.get('tool_use_id'), ('?', None))
                            events.append(('result', (name, key, text_len(b.get('content')))))
                elif c is not None and not d.get('isMeta'):
                    k = classify_user(c)
                    if k:
                        events.append(('turn', k))
    # second pass: carried cost = chars x requests after it until the next compaction
    reqs_after = [0] * len(events)
    count = 0
    for i in range(len(events) - 1, -1, -1):
        k = events[i][0]
        if k == 'compact':
            count = 0
        reqs_after[i] = count
        if k == 'req':
            count += 1
    total_ctx = total_out = total_cache_read = max_ctx = nreq = 0
    model = collections.Counter()
    current_turn = 'user message'
    for i, (k, p) in enumerate(events):
        if k == 'result':
            name, key, n = p
            tool_chars[name] += n
            tool_carried[name] += n * reqs_after[i]
            tool_calls[name] += 1
            if key:
                cmd_chars[key] += n
                cmd_carried[key] += n * reqs_after[i]
                cmd_calls[key] += 1
        elif k == 'req':
            ctx, outt, cr, mod = p
            total_ctx += ctx; total_out += outt; total_cache_read += cr; nreq += 1
            max_ctx = max(max_ctx, ctx); model[mod] += 1
            if not is_sub:
                trigger_tokens[current_turn] += ctx
        elif k == 'turn':
            current_turn = p
            if not is_sub:
                trigger_turns[p] += 1
    if nreq:
        sessions.append({
            'file': os.path.relpath(path, root), 'subagent': is_sub, 'requests': nreq,
            'context_tokens': total_ctx, 'cache_read_tokens': total_cache_read, 'output_tokens': total_out,
            'max_context': max_ctx, 'model': model.most_common(1)[0][0] if model else '',
        })

def top(counter, n=25):
    return [(k, v) for k, v in counter.most_common(n)]

result = {
    'since': since,
    'sessions': sorted(sessions, key=lambda s: -s['context_tokens']),
    'tool_result_tokens': [(k, round(v / CHARS_PER_TOKEN), tool_calls[k]) for k, v in top(tool_chars)],
    'tool_result_carried_tokens': [(k, round(v / CHARS_PER_TOKEN)) for k, v in top(tool_carried)],
    'command_result_tokens': [(k, round(v / CHARS_PER_TOKEN), cmd_calls[k]) for k, v in top(cmd_chars, 30)],
    'command_carried_tokens': [(k, round(v / CHARS_PER_TOKEN)) for k, v in top(cmd_carried, 30)],
    'coordinator_turn_triggers': {k: {'turns': trigger_turns[k], 'context_tokens': trigger_tokens[k]} for k in trigger_turns},
}
if out:
    with open(out, 'w', encoding='utf-8') as fh:
        json.dump(result, fh, indent=1)

def M(x):
    return f'{x / 1e6:.1f}M'

S = result['sessions']
if not S:
    sys.exit(f'No transcripts since {since}.')
main = [s for s in S if not s['subagent']]
total = sum(s['context_tokens'] for s in S)
cache = sum(s['cache_read_tokens'] for s in S)
mreq = sum(s['requests'] for s in main) or 1
mctx = sum(s['context_tokens'] for s in main)
print(f'Since {since}: {len(main)} sessions, {len(S) - len(main)} subagents, {sum(s["requests"] for s in S)} requests')
print(f'Context processed {M(total)}, of which cache re-reads {cache / total:.0%}; output {M(sum(s["output_tokens"] for s in S))}')
print(f'Main sessions: {mreq} requests averaging {mctx / mreq / 1000:.0f}k context')
big = sum(s['context_tokens'] for s in main if s['max_context'] > 350e3)
print(f'Sessions that peaked above 350k: {big / (mctx or 1):.0%} of main-session context')
print()
print('Costliest sessions:')
for s in S[:10]:
    print(f"  {M(s['context_tokens']):>8}  {s['requests']:>5} req  peak {s['max_context'] // 1000}k  {s['model'][:18]:18} {'subagent ' if s['subagent'] else ''}{s['file'][-50:]}")
print()
print('What started the turns (main sessions):')
for k, v in sorted(result['coordinator_turn_triggers'].items(), key=lambda x: -x[1]['context_tokens']):
    print(f"  {k:18} {v['turns']:>5} turns  {M(v['context_tokens'])}")
print()
print('Tool results as re-read in later requests:')
for k, v in result['tool_result_carried_tokens'][:8]:
    print(f'  {k:40} {M(v)}')
print()
print('Shell commands as re-read in later requests:')
for k, v in result['command_carried_tokens'][:10]:
    print(f'  {k:40} {M(v)}')
