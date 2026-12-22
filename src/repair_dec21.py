"""One-time, content-pinned replacement of two existing full narrations."""
import hashlib
import re

import checkpoints
import feed
import storage
import tts
from monitoring import GenerationReport
from narration import table_script
from substack import html_to_text

CAMELS = 'post-6fc20c48b7d8e299e0416c1a'
ASTRA = 'post-4189804fb57d3c52c35e9c34'
ORIGINAL = {
    CAMELS: ('48461469974c5e4fa3c0b460d26ba8291ed0a60642e53abf5abb16b186ddc401',
             'Futility Closet. 17 Camels.'),
    ASTRA: ('2ae71e6f0eb6c26e5689ae0dd0991bca73f1cfbb880c74c1ddefc4e2a2448956',
            'Marginal Revolution. Astra on U.S. Institutions Most In Need of Reform. By Alex Tabarrok.'),
}


def script(key, notes):
    text = html_to_text(notes)
    if hashlib.sha256(text.encode()).hexdigest() != ORIGINAL[key][0]:
        raise ValueError('Published article changed, aborting audio correction')
    if key == CAMELS:
        return text.removeprefix('Image: Wikimedia Commons\n').removesuffix(' He adds:')
    # Recover the column boundaries from this exact edition of the show notes.
    lines = text.splitlines()
    rating = r' (Very high|High|Medium|Extreme)'
    ranks = [re.fullmatch(r'(\d+) (.+?)' + rating * 4, line).groups() for line in lines[13:23]]
    costs = [line.split(' $') for line in lines[29:36]]
    lines[28:36] = [table_script(['source of waste', 'Estimated annual cost'],
                                 [(label, '$' + cost) for label, cost in costs])]
    lines[12:23] = [table_script(['Rank', 'Institution or sector', 'Resource waste',
                                  'Weak staffing correction', 'Mission drift', 'Potential economic benefit of reform'], ranks)]
    return '\n'.join(lines)


def repair(settings, state):
    by_id = {e['guid']: e for e in state['episodes']}
    count = 0
    for key, (_, intro) in ORIGINAL.items():
        item = by_id[key]
        name = key + '-revised.mp3'
        if item['file'] == name:
            continue
        if item['file'] != key + '.mp3' or not tts.english_voice():
            raise ValueError('Unexpected enclosure or voice')
        body = script(key, item['description_html'])
        target = settings.site / 'episodes' / name
        with checkpoints.use(settings.state_dir), tts.episode_logging(key):
            # Preserve the original, single RSS identity and the complete article.
            tts.synthesize_full(body, target, None, intro)
        seconds = tts.duration(target, verify=True)
        if not 0.8 * item['duration'] <= seconds <= 1.6 * item['duration']:
            raise ValueError('Unexpected replacement audio length')
        item.update(file=name, duration=seconds, bytes=target.stat().st_size,
                    enclosure_url=f'{settings.site_url}/episodes/{name}')
        count += 1
    path = settings.site / 'feed.xml'
    feed.write(path, feed.build(settings.site_url, state['episodes'], feed.title(path)))
    storage.save(settings, state)
    GenerationReport(attempted_articles=count, created_articles=count, created_audio_files=count,
                     queued_articles=len(state['retry'])).emit()
    print(f'Verified {count} replacement narrations.')
    return 0
