"""Remember where things were last seen, so the next run looks there first.

Stored in ~/ament_ws/cube_dataset/position_cache.json (gitignored; robot-local):
    cube_ext   arm extension (m) at which the wrist camera saw the cube from above
    cube_xyz   last cube top-face center (base_link, m)
    tag_ext    arm extension (m) at which the wrist camera found the fixture tag
    tag_xyz    last fixture tag center (base_link, m)
Nothing here is trusted blindly: callers look at the cached spot first and fall back to
their normal scan when the thing is not there. Delete the file to forget everything.
"""
import json
import os
import time

PATH = os.path.expanduser('~/ament_ws/cube_dataset/position_cache.json')


def load():
    try:
        with open(PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def get(key, default=None):
    return load().get(key, default)


def update(**values):
    data = load()
    for k, v in values.items():
        data[k] = v.tolist() if hasattr(v, 'tolist') else v
    data['updated'] = time.strftime('%Y-%m-%d %H:%M:%S')
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        tmp = PATH + '.tmp'
        with open(tmp, 'w') as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, PATH)
    except OSError:
        pass
