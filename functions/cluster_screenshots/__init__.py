import random
import math
import concurrent.futures
import queue
import json
import traceback
from pathlib import Path
from io import BytesIO

import requests
import numpy as np
from PIL import Image
from openai import OpenAI

from sklearn.manifold import TSNE
from scipy.spatial.distance import cdist

from cluster_screenshots.tsne_params import TSNEParams
from cluster_screenshots.calc_tsne import cluster_screenshots_inner

try:
    from lapjv import lapjv
except ImportError:
    pass
from sklearn.cluster import AgglomerativeClustering

from firebase_admin import storage
from firebase_admin import firestore

from config import OPENAI_KEY, CHRONOMAPS_API_URL, BUCKET_NAME
from shared import CHAT_MODEL

bucket = storage.bucket(name=BUCKET_NAME)
db = firestore.client()

EXTRACT_TITLE_INSTRUCTIONS = Path(__file__).with_name('EXTRACT_TITLE_PROMPT.md').read_text().strip()

class ThreadPoolExecutorWithQueueSizeLimit(concurrent.futures.ThreadPoolExecutor):
    def __init__(self, maxsize=32, *args, **kwargs):
        super().__init__(*args, max_workers=32, **kwargs)
        self._work_queue = queue.Queue(maxsize=maxsize)

def upload_image(image, tile_size, w, h, prefix, zoom, x, y, params: TSNEParams):
    target = Image.new('RGB', (tile_size, tile_size), params.BG_COLOR)
    left = min(x * tile_size, w)
    upper = min(y * tile_size, h)
    right = min(left + tile_size, w)
    lower = min(upper + tile_size, h)
    target.paste(image.crop((left, upper, right, lower)), (0, 0))
    buff = BytesIO()
    target.save(buff, format='png', compress_level=0)
    buff.seek(0)
    blob = bucket.blob(f'tiles/{prefix}/{zoom}/{x}/{y}.png')
    blob.cache_control = 'public, max-age=600'
    blob.upload_from_file(buff, content_type='image/png')
    blob.make_public()
    del target
    del buff
    del blob

def create_tiles(prefix: str, image: Image, params: TSNEParams):
    w, h = image.size
    tile_size = 256
    num_tiles = math.ceil(w / tile_size), math.ceil(h / tile_size)
    zoom_level = math.ceil(math.log2(max(num_tiles)))
    max_zoom = 8
    min_zoom = 8 - zoom_level
    yield dict(msg=f"Tiles: {prefix} ({w}x{h}) -> {num_tiles[0]}x{num_tiles[1]} ({tile_size}px) {zoom_level} zoom levels")

    futures = []
    with ThreadPoolExecutorWithQueueSizeLimit() as executor:
        for z in range(zoom_level):
            zoom = max_zoom - z
            skip = 2**z
            _num_tiles = tuple(math.ceil(n / skip) for n in num_tiles)
            yield dict(msg=f"Zoom {zoom}: {_num_tiles[0]}x{_num_tiles[1]} ({tile_size}px)")
            if skip > 1:
                image = image.resize((w // 2, h // 2), Image.Resampling.LANCZOS)
                w, h = image.size
            for x in range(_num_tiles[0]):
                # os.makedirs(f'tiles/{prefix}/{zoom}/{x}', exist_ok=True)
                yield dict(msg=f"Zoom {zoom}: row {x}/{_num_tiles[0]}")
                for y in range(_num_tiles[1]):
                    futures.append(executor.submit(upload_image, image, tile_size, w, h, prefix, zoom, x, y, params))
                    # target.save(f'tiles/{prefix}/{zoom}/{x}/{y}.png', format='PNG', compress_level=0)

    # A failed upload_image leaves a tile either missing or private (403 for
    # readers), so don't let it pass silently.
    errors = [f.exception() for f in futures]
    errors = [e for e in errors if e is not None]
    if errors:
        for error in errors[:5]:
            traceback.print_exception(type(error), error, error.__traceback__)
        raise RuntimeError(f'{len(errors)}/{len(futures)} tile uploads failed for {prefix}: {errors[0]!r}')

def extract_cluster_title(client, taglines, previous=None):
    taglines = f'- {"\n- ".join(taglines)}'
    if previous:
        previous = f'- {"\n- ".join(previous)}'
        previous = 'To avoid repeating themes which were already used, NEVER repeat any item from the following list (either exactly or similarly).\nBe more exact, specific and creative to make sure your response is unique and clearly distinguishable from the following:\n' + previous
    else:
        previous = ''
    prompt = EXTRACT_TITLE_INSTRUCTIONS.replace(':TAGLINES:', taglines).replace(':PREVIOUS:', previous)

    completion = client.chat.completions.create(
        model=CHAT_MODEL,
        messages=[
            {
                "role": "user",
                "content": [
                    { "type": "text", "text": prompt },
                ],
            }
        ],
        response_format={
            "type": 'json_object'
        }
    )
    # print(f'PPPP\n{prompt}\n\n{completion.choices[0].message.content}')
    content = completion.choices[0].message.content
    content = json.loads(content)
    return content

def find_clusters(records, tsne, info):
    client = OpenAI(api_key=OPENAI_KEY)
    n_clusters = min(10, len(records) // 3)
    clustering = AgglomerativeClustering(n_clusters=n_clusters, metric='euclidean', distance_threshold=None, linkage='ward')
    clustering.fit(tsne)
    labels = clustering.labels_
    all_labels = set(labels)
    num_clusters = len(all_labels)
    print(f'num_clusters: {num_clusters}')
    label_counts = []
    record_positions = dict(
        (i['id'], i['pos'])
        for i in info['grid']
    )
    # Records without a screenshot_url end up in the grid with empty metadata,
    # and records whose image failed to render aren't in the grid at all.
    records_rotations = dict(
        (i['id'], i['metadata'].get('rotate', 0))
        for i in info['grid']
    )
    for _label in all_labels:
        cluster_indexes = [idx for idx, label in enumerate(labels) if label == _label]        
        cluster_members = list(map(lambda x: records[x], cluster_indexes))
        label_counts.append((_label, len(cluster_members), cluster_indexes, cluster_members))

    label_counts.sort(key=lambda x: x[1], reverse=True)
    total = 0
    titles = []
    previous = []

    for label, count, indexes, members in label_counts:
        if count < 3:
            break
        yield dict(msg=f'Cluster {label} size: {count}, {count / len(records) * 100:.2f}% of total')
        cluster_positions = [
            record_positions[member['_id']]
            for member in members
            if member['_id'] in record_positions
        ]
        if not cluster_positions:
            yield dict(msg=f'Cluster {label}: no members made it onto the grid, skipping')
            continue
        taglines = [member['future_scenario_description'] for member in members]

        title = extract_cluster_title(client, taglines, previous)
        previous.append(title['english'])
        cluster_positions_bounds = [
            [min([pos[0] for pos in cluster_positions]) , min([pos[1] for pos in cluster_positions]) ],
            [max([pos[0] for pos in cluster_positions]) + 1, max([pos[1] for pos in cluster_positions]) + 1]
        ]
        cluster_rotations = [
            records_rotations.get(member['_id'], 0)
            for member in members
        ]
        cluster_average_rotation = sum(cluster_rotations) / len(cluster_rotations)
        titles.append(
            dict(
                title=title,
                bounds=cluster_positions_bounds,
                average_rotation=cluster_average_rotation,
            )
        )

        yield dict(msg=f'Cluster {label}: #{count}, {title["english"]}')

        total += count
        if total > 0.95 * len(records):
            break
    info['clusters'] = titles

def convert_coords(coords, conversion_ratio):
    x, y = coords
    conv_x, conv_y = conversion_ratio
    x = x * conv_x
    y = -y * conv_y
    return y, x

def convert_bounds(bounds, conversion_ratio):
    y1, x1 = convert_coords(bounds[0], conversion_ratio)
    y2, x2 = convert_coords(bounds[1], conversion_ratio)
    return [[min(y1, y2), min(x1, x2)], [max(y1, y2), max(x1, x2)]]

def convert_all_coords(info):
    conversion_ratio = info['conversion_ratio']
    if 'clusters' in info:
        for cluster in info['clusters']:
            cluster['geo_bounds'] = convert_bounds(cluster['bounds'], conversion_ratio)
    for grid in info['grid']:
        pos = grid['pos'][0] + 0.5, grid['pos'][1] + 0.5
        grid['geo_pos'] = convert_coords(pos, conversion_ratio)
        grid['geo_bounds'] = convert_bounds([[grid['pos'][0], grid['pos'][1]], [grid['pos'][0] + 1, grid['pos'][1] + 1]], conversion_ratio)

NUM_SETS = 16


def next_set_id(tag_info):
    """
    Where the next run writes, and which set holds the tiles being served.

    Sets cycle so the one in use stays servable while the next is written. A run with
    skip_tiles publishes a set that has a layout but no tiles; the tile map keeps reading
    `tiles_set_id`, the last set that has them, so the cycle steps over it rather than
    write a layout on top of tiles it does not match.
    """
    set_id = tag_info['set_id']
    # Before skip_tiles existed every published set had tiles.
    tiles_set_id = tag_info.get('tiles_set_id', set_id)
    set_id = (set_id + 1) % NUM_SETS
    if set_id == tiles_set_id:
        set_id = (set_id + 1) % NUM_SETS
    return set_id, tiles_set_id


def cluster_screenshots(config, tag=None, add_title=True, if_changed=False, skip_tiles=False):
    yield dict(msg=f'Config: {config}, tag: {tag}, add_title: {add_title}, if_changed: {if_changed}, skip_tiles: {skip_tiles}')
    config = config.split(';') if config else []
    config = [c.strip().split(':') for c in config if c.strip()]
    params = TSNEParams(
        OPENAI_KEY=OPENAI_KEY,
        CHRONOMAPS_API_URL=CHRONOMAPS_API_URL,
        ADD_TITLE=add_title,
        SKIP_TILES=skip_tiles,
    )

    if tag is None:
        if len(config) > 0:
            tag = config[0][0]
        else:
            tag = 'empty'

    global_config_blob = bucket.blob(f'tiles/{tag}/config.json')
    set_id = 0
    tiles_set_id = None
    tiles_state_hash = None
    state_hash = None
    if global_config_blob.exists():
        content = global_config_blob.download_as_text()
        try:
            tag_info = json.loads(content)
            set_id, tiles_set_id = next_set_id(tag_info)
            # "Unchanged" means unchanged since the tiles were last cut: a skip_tiles run
            # must not talk the next scheduled run out of cutting them.
            tiles_state_hash = tag_info.get('tiles_state_hash', tag_info.get('state_hash'))
            state_hash = tiles_state_hash if if_changed else None
        except Exception as e:
            print('Error loading config:', e)
            pass

    prefix = f'{tag}/{set_id}'

    for msg in cluster_screenshots_inner(config, params, state_hash):
        if 'action' in msg:
            if msg['action'] == 'tiles':
                yield from create_tiles(prefix, msg['image'], params)
            if msg['action'] == 'clusters':
                info = msg['info']
                records = msg['records']
                grid = msg['grid']
                # A too-small workspace arrives with its single cluster already set.
                if len(records) > 0 and 'clusters' not in info:
                    yield from find_clusters(records, grid, info)

                convert_all_coords(info)

                blob = bucket.blob(f'tiles/{prefix}/config.json')
                blob.cache_control = 'no-cache'
                blob.upload_from_string(json.dumps(info), content_type='application/json')
                blob.make_public()

                global_config_blob.cache_control = 'no-cache'
                if not skip_tiles:
                    tiles_set_id, tiles_state_hash = set_id, info['state_hash']
                global_config_blob.upload_from_string(json.dumps(dict(
                    set_id=set_id, state_hash=info['state_hash'], update_time=info['update_time'],
                    tiles_set_id=tiles_set_id, tiles_state_hash=tiles_state_hash,
                )), content_type='application/json')
                global_config_blob.make_public()

                yield dict(msg=f'Config uploaded: {blob.public_url}')
            if msg['action'] == 'save_image':
                image = msg['image']
                path = msg['path']
                metadata = msg['metadata']
                yield dict(msg=f'Saving enhanced image to {path}')
                blob = bucket.blob(path)
                buff = BytesIO()
                image.save(buff, format='jpeg', quality=90, optimize=True, progressive=True)
                buff.seek(0)
                blob.upload_from_file(buff, content_type='image/jpeg')
                blob.make_public()
                metadata['url'] = blob.public_url
        else:
            yield msg

def cluster_screenshots_all(config_tag_tuples, add_title=False, if_changed=True):
    for collection in db.collections():
        ref = collection.document('.config')
        if ref.get().exists:
            config = ref.get().to_dict()
            config_tag_tuples.append((
                f'{collection.id}:{config["keys"]["admin"]}:3',
                collection.id
            ))
    for config, tag in config_tag_tuples:
        # One bad workspace used to abort the whole batch, leaving every workspace
        # after it un-regenerated.
        try:
            yield from cluster_screenshots(config, tag=tag, add_title=add_title, if_changed=if_changed)
        except Exception as e:
            traceback.print_exc()
            yield dict(msg=f'FAILED to cluster {tag}: {e!r}')