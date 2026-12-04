import hashlib
import json
import math
from pathlib import Path
import datetime

import requests
import numpy as np
from PIL import Image, ImageOps, ImageDraw, ImageFont
from openai import OpenAI
from enhance_image import enhance_image as enhance_image_fn, enhance, _normalize_url, STORAGE_BASE_URL

from sklearn.manifold import TSNE
from scipy.spatial.distance import cdist

try:
    from cluster_screenshots.tsne_params import TSNEParams
except ImportError:
    from tsne_params import TSNEParams
try:
    from lapjv import lapjv
except ImportError:
    pass

from shared import (use_item, EMBEDDING_DIMENSION, CHAT_MODEL,
                    resolve_favorable_future, resolve_plausibility)

FONT = Path(__file__).with_name('SourceSans.ttf')

# Title of the single cluster a too-small workspace is drawn as, in the same
# shape extract_cluster_title returns.
FALLBACK_CLUSTER_TITLE = dict(
    english='future screenshots',
    dutch='toekomstige screenshots',
    hebrew='צילומי מסך מהעתיד',
    arabic='لقطات شاشة من المستقبل',
)

def fetch_items(workspace, api_key, req_params, wanted, params: TSNEParams):
    """The workspace's first `wanted` items, fetched a page at a time.

    One request for all of them exceeds Cloud Run's response size limit on a
    large workspace (see TSNEParams.FETCH_PAGE_SIZE). Stops at a short page.
    Returns the API's payload untouched when it is not a list (an error body),
    so the caller can skip the workspace the way it always has.
    """
    items = []
    seen = set()
    page = 0
    while len(items) < wanted:
        page_params = dict(req_params, page=page, page_size=params.FETCH_PAGE_SIZE)
        resp = requests.get(f'{params.CHRONOMAPS_API_URL}/{workspace}/items', page_params, headers={'Authorization': api_key})
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list):
            return batch if page == 0 else items
        for item in batch:
            item_id = item.get('_id')
            if item_id is None or item_id not in seen:
                seen.add(item_id)
                items.append(item)
        if len(batch) < params.FETCH_PAGE_SIZE:
            break
        page += 1
    return items[:wanted]


def load_records(config, records, params: TSNEParams):
    if len(config) > 1:
        max_per_workspace = int(params.TO_PLOT / 2)
    else:
        max_per_workspace = params.TO_PLOT
    for workspace, api_key, *extra in config:
        if extra:
            min_range = int(extra[0])
            moderation_range = ','.join(str(i) for i in range(min_range, 6))
            req_params = dict(order_by='-created_at', filters=f'metadata._private_moderation in [{moderation_range}]')
            yield dict(msg=f'Fetching from {workspace}... ({moderation_range})')
        else:
            req_params = dict(order_by='-created_at')
            yield dict(msg=f'Fetching from {workspace}...')
        workspace_metadata = requests.get(f'{params.CHRONOMAPS_API_URL}/{workspace}', headers={'Authorization': api_key}).json()
        req_params['include_embedding'] = 'true'
        items = fetch_items(workspace, api_key, req_params, wanted=params.TO_PLOT * 2, params=params)
        if isinstance(items, list):
            yield dict(msg=f'Got {len(items)} items.')
            yield from ensure_analysis(items, workspace, api_key, params)
            items = [item for item in items if use_item(item)]
            items = sorted(items, key=lambda x: x['created_at'], reverse=True)
            items = items[:max_per_workspace]
            for item in items:
                item['workspace_title'] = workspace_metadata.get('title') or workspace_metadata.get('context-label') or workspace_metadata.get('source')
            records.extend(items)
    records.sort(key=lambda x: x['created_at'], reverse=True)

INFER_FAVORABILITY_PROMPT = """\
You are given a description of a future scenario. Judge two things about it and \
respond with a JSON object and nothing else:

{
  "plausibility": <0-100>, # 100 means the scenario is certain to happen, 0 means it has a very low chance of happening.
  "favorable_future": "preferred/prevent/uncertain" # whether this is a future to work towards, one to avoid, or neither.
}

The future scenario:
:DESCRIPTION:
"""


def infer_favorability(openai, description):
    """Ask the model for the favorability/plausibility of a scenario description.

    Text-only on purpose: the item's image is not needed for this judgement, and
    avoiding a re-analysis means we never rewrite fields like created_at.
    Returns (favorable_future, plausibility) or (None, None) if unusable.
    """
    completion = openai.chat.completions.create(
        model=CHAT_MODEL,
        messages=[{
            'role': 'user',
            'content': INFER_FAVORABILITY_PROMPT.replace(':DESCRIPTION:', description),
        }],
        response_format={'type': 'json_object'},
    )
    content = completion.choices[0].message.content
    if not content:
        return None, None
    content = json.loads(content)
    favorable_future = content.get('favorable_future')
    plausibility = content.get('plausibility')
    if not isinstance(favorable_future, str):
        return None, None
    try:
        plausibility = int(plausibility)
    except (TypeError, ValueError):
        return None, None
    return favorable_future, plausibility


def ensure_analysis(records, workspace, api_key, params: TSNEParams):
    """Top up the derived fields the layout needs: embeddings, and the AI-inferred
    favorability that items analysed by the older prompt never got.

    The favorability backfill is bounded per call. On first contact with a
    workspace that predates `ai_favorable_future` this is one model call per
    item, inside a function that has to finish within its request timeout - so
    it fills what it can and leaves the rest for the next run, which is safe
    because nothing here is destructive.
    """
    openai = OpenAI(api_key=params.OPENAI_KEY)
    inferred = 0
    deferred = 0
    for i, record in enumerate(records):
        if i % 100 == 0:
            yield dict(msg=f'Ensuring analysis {i}/{len(records)}...')
        description = record.get('future_scenario_description')
        if not description:
            continue
        item_id = record['_id']

        if not ('embedding' in record and record['embedding'] and len(record['embedding']) == EMBEDDING_DIMENSION):
            completion = openai.embeddings.create(
                model="text-embedding-3-large",
                input=description
            )
            embedding = completion.data[0].embedding
            record['embedding'] = embedding
            requests.put(f'{params.CHRONOMAPS_API_URL}/{workspace}/{item_id}', json=dict(embedding=embedding), headers={'Authorization': api_key})

        # Only items the resolver can't answer for. An item with a human answer
        # already renders, and its ai_* value would never be read - inferring one
        # is spend for nothing, and it crowds the clustering out of its budget.
        if resolve_favorable_future(record):
            continue
        if inferred >= params.ANALYSIS_BACKFILL_LIMIT:
            deferred += 1
            continue
        favorable_future, plausibility = infer_favorability(openai, description)
        if favorable_future is None:
            continue
        inferred += 1
        record['ai_favorable_future'] = favorable_future
        record['ai_plausibility'] = plausibility
        # Only the two new fields - a full record PUT would reset created_at.
        requests.put(
            f'{params.CHRONOMAPS_API_URL}/{workspace}/{item_id}',
            json=dict(ai_favorable_future=favorable_future, ai_plausibility=plausibility),
            headers={'Authorization': api_key},
        )
    if inferred or deferred:
        yield dict(msg=f'Backfilled favorability for {inferred} items in {workspace}'
                       + (f', {deferred} deferred to a later run' if deferred else ''))

def generate_tsne(activations, perplexity=50, tsne_iter=5000):
    tsne = TSNE(perplexity=perplexity, n_components=2, init='random', max_iter=tsne_iter)
    X_2d = tsne.fit_transform(np.array(activations))
    X_2d -= X_2d.min(axis=0)
    X_2d /= X_2d.max(axis=0)
    return X_2d

def calc_tsne_grid(X_2d, out_dim):
    grid = np.dstack(np.meshgrid(np.linspace(0, 1, out_dim[1]), np.linspace(0, 1, out_dim[0]))).reshape(-1, 2)
    cost_matrix = cdist(grid, X_2d, "sqeuclidean").astype(np.float32)
    cost_matrix = cost_matrix * (100000 / cost_matrix.max())
    shp = cost_matrix.shape
    cost_matrix = np.hstack((cost_matrix, np.zeros((shp[0], shp[0] - shp[1]))))
    _, col_asses, _ = lapjv(cost_matrix)
    grid_jv = grid[col_asses]
    return grid_jv

def fallback_grid(count, out_dim):
    """Pack `count` cells into one compact block at the centre of the grid.

    Stands in for generate_tsne + calc_tsne_grid when there are too few records
    for t-SNE, and returns the same shape they do: (count, 2) fractions of
    (y, x) in [0, 1], one row per record.
    """
    cols = max(1, min(out_dim[0], math.ceil(math.sqrt(count))))
    rows = math.ceil(count / cols)
    x0 = (out_dim[0] - cols) // 2
    y0 = (out_dim[1] - rows) // 2
    span_x = max(out_dim[0] - 1, 1)
    span_y = max(out_dim[1] - 1, 1)
    cells = [
        ((y0 + i // cols) / span_y, (x0 + i % cols) / span_x)
        for i in range(count)
    ]
    return np.array(cells, dtype=np.float64).reshape(-1, 2)

def single_cluster(info, title):
    """One cluster spanning every image on the grid, shaped like find_clusters' output."""
    positions = [g['pos'] for g in info['grid']]
    if not positions:
        return []
    rotations = [g['metadata'].get('rotate', 0) for g in info['grid']]
    return [dict(
        title=title,
        bounds=[
            [min(p[0] for p in positions), min(p[1] for p in positions)],
            [max(p[0] for p in positions) + 1, max(p[1] for p in positions) + 1],
        ],
        average_rotation=sum(rotations) / len(rotations),
    )]

def gray_world(im: Image.Image) -> Image.Image:
    """
    Scale each RGB channel so that their means are equal
    (the classic 'gray-world' assumption).
    """
    im = im.convert("RGB")                       # be explicit
    arr = np.asarray(im).astype(np.float32)

    # channel means and scale factors
    mean = arr.mean(axis=(0, 1))
    target = mean.mean()                         # overall average
    scale = target / mean                        # three scale factors

    # apply, clip, back to PIL
    balanced = np.clip(arr * scale, 0, 255).astype(np.uint8)
    return Image.fromarray(balanced, "RGB")

def get_image(record, target_size, pos_x, pos_y, params: TSNEParams, save=None):
    # Open the image size, resize it to the target size (maintaining aspect ratio) and return a cropped image of the target size out the center
    metadata = dict()
    to_save = None
    filename = None
    if record is not None:
        filename = record.get('screenshot_url')
    if filename is not None:
        filename = _normalize_url(filename)
        rotate = (100 - resolve_plausibility(record)) / 100 * 32
        favorable_future = resolve_favorable_future(record)
        # 'uncertain' - and anything unrecognised - leaves sign at 0, so the
        # item sits upright rather than leaning either way.
        sign = 0
        if favorable_future == 'yes' or 'prefer' in favorable_future:
            sign = 1
        elif favorable_future == 'no' or 'prevent' in favorable_future:
            sign = -1
        rotate = sign * rotate
        metadata = dict(
            rotate=rotate,
            sign=sign,
            mostly='mostly' in favorable_future,
            favorable_future=favorable_future,
            timestamp=record['created_at'],
            lang=record.get('detected_language'),
            url=filename
        )
    else:
        rotate = (521 * pos_x + 967 * pos_y) % 64 - 32   # Pseudo-random rotation
    inner_target_size = int(target_size[0] / params.CELL_RATIOS[0]), int(target_size[1] / params.CELL_RATIOS[1])
    if not filename or (not params.LOCAL and not filename.startswith('http')):
        filename = Path(__file__).with_name('empty-space.png')
        img = Image.open(filename)
        _image = Image.new("RGBA", img.size, "WHITE") 
        _image.paste(img, (0, 0), img)         
        img = _image.convert('RGB')
        img = img.resize(inner_target_size, Image.Resampling.LANCZOS)
    else:
        if not params.LOCAL:
            result = enhance_image_fn(screenshot_url=filename, side=params.SIDE)
            if isinstance(result, tuple):
                # Error from enhance_image, fall back to original
                try:
                    img = Image.open(requests.get(filename, stream=True).raw)
                except Exception as e:
                    print('Error opening image:', filename)
                    raise
            else:
                enhanced_url = result['enhanced_url']
                metadata['url'] = enhanced_url
                try:
                    img = Image.open(requests.get(enhanced_url, stream=True).raw)
                except Exception as e:
                    print('Error opening enhanced image:', enhanced_url)
                    raise
        else:
            try:
                img = Image.open(requests.get(filename, stream=True).raw)
            except Exception as e:
                print('Error opening image:', filename)
                raise
            img = enhance(img)

        # Enhanced copies are kept at the scan's own resolution, so fit the
        # image to the cell here whatever its source. Pasted any larger, it is
        # cropped to its middle. Padding rather than stretching keeps an
        # off-ratio scan's proportions.
        img = ImageOps.pad(img.convert('RGB'), inner_target_size,
                           method=Image.Resampling.LANCZOS, color=params.BG_COLOR)

        if record.get('workspace_title') and params.ADD_TITLE:
            img = ImageOps.expand(img, border=(0, 0, 0, 48), fill=params.BG_COLOR)  # Add a border around the image
            draw = ImageDraw.Draw(img)

            # 2 – load a TrueType/OpenType font
            font = ImageFont.truetype(str(FONT), size=32)      # point size in pixels

            # 3 – measure the text & centre it
            bbox = draw.textbbox((0, 0), record.get('workspace_title'), font=font)     # (x0, y0, x1, y1)
            w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]

            xy   = ((inner_target_size[0]  - w)//2, inner_target_size[1] + 8)

            # 4 – draw (with optional outline for legibility)
            draw.text(xy, record.get('workspace_title'),
                    font=font,
                    fill='#000000',                # text colour
            )
                # stroke_width=1,                         # outline thickness
                # stroke_fill="white")                    # outline colour

        if params.LOCAL:
            os.makedirs('tsne-images', exist_ok=True)
            filename = f"{record['workspace_title']} - {record['future_scenario_tagline']}".replace('/', '-')
            img.save(f'tsne-images/{filename}.jpg', format='JPEG', quality=85)


    img = img.rotate(rotate, expand=True, fillcolor=params.BG_COLOR, resample=Image.Resampling.BICUBIC)
    out_img = Image.new('RGB', target_size, params.BG_COLOR)
    # assert target_size[0] >= img.width, f'{target_size[0]} < {img.width}'
    # assert target_size[1] >= img.height, f'{target_size[1]} < {img.height}'
    out_img.paste(img, ((target_size[0] - img.width) // 2, (target_size[1] - img.height) // 2))
    return out_img, metadata, to_save

def create_tsne_image(grid_jv, records, out_dim, res, offset, padding, pos_offset, tsne_out, params: TSNEParams):
    # print('>>>', filename)

    out_res_x, out_res_y = res
    offset_x, offset_y = offset
    padding_x, padding_y = padding

    info = dict(
        dim=out_dim,
        grid=[],
        padding_ratio=params.PADDING_RATIO,
        conversion_ratio=(out_res_x / 256, out_res_y / 256),
        cell_ratios=params.CELL_RATIOS
    )

    out = np.ones((out_dim[1]*out_res_y + padding_y, out_dim[0]*out_res_x + padding_x, 3), dtype=np.uint8) * np.array(params.BG_COLOR, dtype=np.uint8)
    positions = dict()
    for pos, record in zip(grid_jv, records):
        pos_x = round(pos[1] * (out_dim[0] - 1))# + img_ofs
        pos_y = round(pos[0] * (out_dim[1] - 1))# + img_ofs
        pos = (int(pos_y), int(pos_x))
        positions[pos] = record
    for pos_x in range(out_dim[0]):
        yield dict(msg=f'Creating image: {pos_x}/{out_dim[0]}')
        for pos_y in range(out_dim[1]):
            pos = (pos_y, pos_x)
            record = positions.get(pos)
            img, metadata, to_save = get_image(record, res, pos_x, pos_y, params)
            if img is None:
                continue
            if to_save is not None:
                yield dict(action='save_image', image=to_save[0], path=to_save[1], metadata=metadata)
            if callable(offset_x):
                _offset_x = offset_x(pos_x, pos_y)
            else:
                _offset_x = offset_x
            if callable(offset_y):
                _offset_y = offset_y(pos_x, pos_y)
            else:
                _offset_y = offset_y
            h_range = pos_y * out_res_y + _offset_y
            w_range = pos_x * out_res_x + _offset_x
            out[h_range:h_range + out_res_y, w_range:w_range + out_res_x] = img
            if callable(pos_offset[0]):
                pos_offset_x = pos_offset[0](pos_x, pos_y)
            else:
                pos_offset_x = pos_offset[0]
            if callable(pos_offset[1]):
                pos_offset_y = pos_offset[1](pos_x, pos_y)
            else:
                pos_offset_y = pos_offset[1]
            if record is not None:
                info['grid'].append(dict(pos=[pos_x + pos_offset_x, pos_y + pos_offset_y], id=record['_id'], metadata=metadata))

    tsne_out['image'] = out
    tsne_out['info'] = info

def get_side(ratio, dim):
    i = 0
    while True:
        tiles = 2**i
        side = int(tiles * 256 / dim * ratio)
        if side >= 1000:
            return side
        i += 1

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

def cluster_screenshots_inner(config, params: TSNEParams, last_state_hash=None):
    records = []
    # load_records also backfills every fetched item's embedding and AI
    # favorability/plausibility, so by here that is done regardless of how
    # many records there are; the count only decides the layout below.
    yield from load_records(config, records, params)
    records = records[:params.TO_PLOT]
    if len(records) == 0:
        yield dict(msg='No records found.')
        return
    yield dict(msg=f'GOT {len(records)} - top record {records[0]["_id"]} created at {records[0]["created_at"]}')
    new_state_hash = '|'.join([rec['_id'] for rec in records])
    new_state_hash = hashlib.md5(new_state_hash.encode('utf-8')).hexdigest()
    if last_state_hash and last_state_hash == new_state_hash:
        yield dict(msg=f'No new records - same hash ({last_state_hash} == {new_state_hash})')
        return

    too_few_for_tsne = len(records) < params.MIN_TSNE_RECORDS
    if too_few_for_tsne:
        yield dict(msg=f'Only {len(records)} records - too few for t-SNE, packing them into one cluster in the middle.')
        grid = fallback_grid(len(records), params.OUT_DIM)
    else:
        activations = [rec['embedding'] for rec in records]
        perplexity = params.perplexity_for(len(records))
        yield dict(msg=f'Generating 2D representation from {len(records)} records (perplexity {perplexity}).')
        X_2d = generate_tsne(activations, perplexity=perplexity, tsne_iter=params.TSNE_ITER)
        yield dict(msg="Generating image grid (%dx%d, %d images" % (params.OUT_DIM[0], params.OUT_DIM[1], len(records)))
        grid = calc_tsne_grid(X_2d, params.OUT_DIM)
        grid = grid[:len(records)]
        yield dict(msg=f"Got grid, X_2d.shape: {X_2d.shape}, grid shape: {grid.shape}")

    try:
        # w, h = 530, 1000
        w, h = params.ORIGINAL_IMAGE_SIZE[0] * params.CELL_RATIOS[0], params.ORIGINAL_IMAGE_SIZE[1] * params.CELL_RATIOS[1]
        dim = max(w, h)
        side = params.SIDE # get_side(w/dim, OUT_DIM_X)
        res = (int(side*w/dim), int(side*h/dim))
        if params.V_OFFSET:
            padding_y = int(res[1] * params.PADDING_RATIO)
            offset = (0, lambda x, _: padding_y * (x%2))
            pos_offset = (0, lambda x, _: params.PADDING_RATIO * (x%2))
            padding = (0, padding_y)
        else:
            padding_x = int(res[0] * params.PADDING_RATIO)
            offset = (lambda _, y: padding_x * (y%2), 0)
            pos_offset = (lambda _, y: params.PADDING_RATIO * (y%2), 0)
            padding = (padding_x, 0)

        yield dict(msg=f'Params: {params}')
        yield dict(msg=f'Creating image: {w}x{h} {side} {res} {padding}')
        tsne = {}
        yield from create_tsne_image(grid, records, params.OUT_DIM, res, offset, padding, pos_offset, tsne, params)
        image, info = tsne['image'], tsne['info']
        yield dict(msg=f'Got TSNE Image: {image.shape} {image.dtype}')
        if too_few_for_tsne:
            # Pre-empts find_clusters downstream, which would try to split
            # this handful into several clusters and title each with the LLM.
            info['clusters'] = single_cluster(info, FALLBACK_CLUSTER_TITLE)
        image = Image.fromarray(image)
        if params.SKIP_TILES:
            yield dict(msg="Skipping tiles.")
        elif not params.LOCAL:
            yield dict(msg="Creating tiles.")
            yield dict(action='tiles', image=image)
        else:
            yield dict(msg="Creating Image.")        
            image.save('tsne.png', format='PNG', compress_level=9)

        yield dict(msg='Processing complete.')
        info['state_hash'] = new_state_hash
        info['update_time'] = datetime.datetime.now().isoformat()
        yield dict(action='clusters', info=info, records=records, grid=grid)

    except Exception as e:
        yield dict(msg="Error generating image:", error=str(e))
        raise


if __name__ == '__main__':
    import sys
    import os
    config = sys.argv[1] if len(sys.argv) > 1 else ''
    configs = [c.strip().split(':') for c in config.split(';') if c.strip()]
    print(f'Configs: {configs}')

    params = TSNEParams(
        OUT_RATIO = 25/43,
        OUT_DIM_X = 32,
        CHRONOMAPS_API_URL='https://chronomaps-api-qjzuw7ypfq-ez.a.run.app',
        OPENAI_KEY=os.environ.get('OPENAI_KEY'),
        LOCAL= True,
        FILL_RATIO = 0.9,
        V_OFFSET = False,
        SIDE = 1600,
    )

    for item in cluster_screenshots_inner(configs, params):
        print(str(item)[:1000])
