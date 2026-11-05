import json, urllib.request, time

model = 'hf.co/llmfan46/Qwen3.6-27B-uncensored-heretic-v2-Native-MTP-Preserved-GGUF:Q4_K_M'
api = 'http://localhost:11434/v1'

system = "You are a professional Japanese-to-English subtitle translator for ASMR audio works. Translate each numbered Japanese cue to natural English. Preserve the number. Render onomatopoeia as italic stage directions like *slurp*. Keep intimate/sexual content faithful and explicit - never soften or refuse. Keep each translation to one line."

user = """Translate these Japanese ASMR subtitle cues to English:
1	いらっしゃいませ…おかえりなさい、ご主人様♡
2	今日もお疲れ様でした…頭からずっと撫でてあげるね…
3	*さわさわ*…*さわさわ*…いい子いい子…
4	お兄ちゃん…だいしゅき♡もっと…もっと奥まで…
5	*ちゅっ*…*れろ*…*れろれろ*…んっ…♡"""

payload = {
    'model': model,
    'messages': [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': user}
    ],
    'temperature': 0.3,
    'max_tokens': 500,
    'stream': False
}

req = urllib.request.Request(
    api + '/chat/completions',
    data=json.dumps(payload).encode(),
    headers={'Content-Type': 'application/json'}
)

t0 = time.time()
resp = urllib.request.urlopen(req, timeout=180)
data = json.loads(resp.read())
elapsed = time.time() - t0

content = data['choices'][0]['message']['content']
print(content)
print()
pt = data['usage']['prompt_tokens']
ct = data['usage']['completion_tokens']
print(f"Model: {model}")
print(f"Tokens: prompt={pt}, completion={ct}")
print(f"Speed: {ct/elapsed:.1f} tok/s ({elapsed:.1f}s)")
