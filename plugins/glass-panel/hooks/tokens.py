"""Sums assistant token usage in a transcript from a byte offset; prints the new state as JSON."""
import json
import sys

path, offset, last_id = sys.argv[1], int(sys.argv[2]), sys.argv[3]
sums = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}

with open(path, "rb") as transcript:
    transcript.seek(offset)
    data = transcript.read()

end = data.rfind(b"\n") + 1  # only whole lines; a line still being written waits for the next call
for line in data[:end].splitlines():
    try:
        entry = json.loads(line)
    except ValueError:
        continue
    message = entry.get("message") if isinstance(entry, dict) else None
    if not isinstance(message, dict) or message.get("role") != "assistant":
        continue
    usage = message.get("usage")
    message_id = message.get("id") or ""
    # One response is written as one line per content block, each carrying the same usage.
    if not isinstance(usage, dict) or message_id == last_id:
        continue
    last_id = message_id
    sums["input"] += usage.get("input_tokens") or 0
    sums["output"] += usage.get("output_tokens") or 0
    sums["cache_read"] += usage.get("cache_read_input_tokens") or 0
    sums["cache_write"] += usage.get("cache_creation_input_tokens") or 0

print(json.dumps({"offset": offset + end, "last_id": last_id, **sums}))
