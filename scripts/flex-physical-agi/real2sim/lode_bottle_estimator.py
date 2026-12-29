"""Upright transparent vessels from images, using two-view circular slices.

The third image is only checked after the two-view model has been frozen.
A coloured *interior* feature can initialise an axis but is never reported
as the lip, an inside diameter, or a liquid measurement.
"""
from __future__ import annotations

from itertools import combinations, product

import cv2 as cv
import numpy as np

if __package__:
    from .deck_self_calibration import VIEWS, rays, triangulate
else:
    from deck_self_calibration import VIEWS, rays, triangulate

ANGLE = np.arange(56) * (2*np.pi / 56)
UNIT = np.column_stack((np.cos(ANGLE), np.sin(ANGLE), np.zeros_like(ANGLE)))


def empty_bottle(status="unknown", reason="insufficient_geometry"):
    return dict(status=status, slot="unknown", change_event="unknown", mouth_center_mm=None,
                outer_diameter_mm=None, inner_diameter_mm=None, height_mm=None,
                uncertainty_mm=dict(xy=None, z=None, diameter=None), envelope_profile_mm=[],
                reconstruction=dict(primary_views=[], verification_view=None, third_view_verified=False,
                                    third_view_reproj_px=None, third_view_iou=None,
                                    virtual_render_iou=None, reason=reason),
                overlays_px={v: {"ring_px": []} for v in VIEWS},
                unknown_fields=["inner_diameter_mm", "liquid_level_mm"])


def _sample(field, uv, outside=0):
    """Subpixel lookup, preserving the batch shape of an N x L ring bank."""
    pts = np.asarray(uv, np.float32).reshape(-1, uv.shape[-2], 2)
    return cv.remap(field, pts, None, cv.INTER_LINEAR, borderMode=cv.BORDER_CONSTANT,
                    borderValue=outside).reshape(uv.shape[:-1])


def _rings(cam, models):
    q = models[:, None, :3] + models[:, None, 3:] * UNIT
    return cam.project(q.reshape(-1, 3)).reshape(len(models), len(UNIT), 2)


class Evidence:
    def __init__(self, image, cam, hint):
        self.cam, self.hint = cam, hint
        self.gray = cv.cvtColor(image, cv.COLOR_BGR2GRAY)
        # Channel differences often survive a transparent foreground when
        # brightness alone cannot separate it from a lit background.
        self.chroma = cv.subtract(image[:, :, 0], image[:, :, 2])
        self.image = image
        edge_input = cv.GaussianBlur(image, (5, 5), 1.) if np.size(getattr(cam, "dist", [])) else image
        self.edges = cv.Canny(edge_input, 22, 52, L2gradient=True)
        self.distance = cv.distanceTransform(cv.bitwise_not(self.edges), cv.DIST_L2, 3)
        self.support = cv.GaussianBlur(self.chroma, (5, 5), 1.)
        self.tilt = abs(cam.R[2, 2])
        self.scale = max(1., min(cam.size) / 600.)

    def inside_roi(self, p):
        box = self.hint.get("roi_px")
        if box is None:
            return True
        x, y, u, v = box
        return x <= p[0] <= u and y <= p[1] <= v

    def cores(self):
        """Compact high-contrast regions, including partial elliptical arcs."""
        b = self.chroma
        hist = cv.calcHist([b], [0], None, [256], [0, 256]).ravel().cumsum()
        threshold = max(70, int(np.searchsorted(hist, hist[-1]*.999)*.77))
        mask = cv.morphologyEx(cv.inRange(b, threshold, 255), cv.MORPH_CLOSE,
                                np.ones((5, 5), np.uint8))
        out = []
        for c in cv.findContours(mask, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_NONE)[0]:
            if len(c) < 24 or cv.contourArea(c) < 100*self.scale**2:
                continue
            (x, y), (a, d), _ = cv.fitEllipse(c)
            if a < 9*self.scale or a < .35*d or d > .45*min(self.cam.size) or not self.inside_roi((x, y)):
                continue
            fill = cv.contourArea(c) / (.25*np.pi*a*d)
            if .81 < fill < 1.08:
                out.append((np.array([x+.5, y+.5]), d/2, min(fill, 1.)))
        return sorted(out, key=lambda p: p[2], reverse=True)[:8]

    def circles(self):
        """Top-like camera. Rectify unequal focal lengths before circle voting."""
        fx, fy = self.cam.K.diagonal()[:2]
        ratio = fx/fy
        g = cv.resize(self.gray, None, fx=1., fy=ratio)
        circles = cv.HoughCircles(cv.GaussianBlur(g, (5, 5), 1.), cv.HOUGH_GRADIENT_ALT,
                                  1.5, 12*self.scale, param1=100, param2=.70,
                                  minRadius=round(9*self.scale), maxRadius=round(.18*min(g.shape)))
        if circles is None:
            return []
        return [(np.array([x, y/ratio]), float(r)) for x, y, r in circles[0]
                if self.inside_roi((x, y/ratio))][:20]

    def lateral(self):
        """Edge-on rims collapse to lines. Find opposing wall edges starting
        at the same horizontal transition, including over textured racks."""
        a = self.image
        h, w = self.gray.shape
        def gradient(i):
            channels = cv.split(cv.Sobel(a, cv.CV_16S, i, 1-i))
            b, g, r = map(cv.convertScaleAbs, channels)
            return cv.max(cv.max(b, g), r)
        dx, dy = gradient(1), gradient(0)
        # Long contiguous columns with contrast, allowing short gaps.
        col = cv.morphologyEx((dx > 34).astype(np.uint8), cv.MORPH_CLOSE, np.ones((6, 1), np.uint8))
        band = max(12, round(.055*h))
        future = cv.boxFilter(col, cv.CV_32F, (1, band), anchor=(0, 0))
        past = cv.boxFilter(col, cv.CV_32F, (1, 10), anchor=(0, 9))
        starts = (future > .85) & (past < .4) & (dy > 22) & (col != 0)
        # Cumulative edge counts avoid rescanning the same lip hundreds of
        # times in a rack. Only binary gradient thresholds are used here.
        horizontal = cv.dilate(np.uint8(dy > 30), np.ones((5, 1), np.uint8))
        row_hits = np.pad(horizontal.cumsum(axis=1, dtype=np.int32), ((0, 0), (1, 0)))
        vertical = cv.dilate(col, np.ones((1, 3), np.uint8))
        wall_hits = np.pad(vertical.cumsum(axis=0, dtype=np.int32), ((1, 0), (0, 0)))
        yx = np.argwhere(starts)
        if not len(yx):
            return []
        out = []
        for y in np.unique(yx[:, 0]):
            if y < 6 or y+band >= h:
                continue
            xs = np.unique(yx[np.abs(yx[:, 0]-y) <= 2, 1])
            # One top corner may merge with an occluding nozzle. Complete
            # the pair only with a long, uninterrupted current-frame wall.
            extent = min(h, y+3*band)
            if len(xs) <= 12 and extent-y >= 2*band:
                columns = (dx[y+2:extent] > 34).mean(0)
                strong = np.flatnonzero((columns > .88) & (past[y] < .7))
                xs = np.union1d(xs, strong)
            if len(xs) > 60:
                continue
            xs = [int(np.mean(g).round()) for g in np.split(xs, np.nonzero(np.diff(xs)>2)[0]+1)]
            for l, r in combinations(xs, 2):
                d = r-l
                if d < .035*w or d > .35*w or not self.inside_roi(((l+r)/2, y)):
                    continue
                top = (row_hits[y, r]-row_hits[y, l])/d
                if top < .56:
                    continue
                end = min(h, y+max(band, int(.95*d)))
                wall = min(wall_hits[end, x]-wall_hits[y, x] for x in (l, r))/(end-y)
                if wall < .55:
                    continue
                inner = self.chroma[y+2:y+band, l+2:r-2]
                glass = np.mean((inner > 32) & (inner < 135))
                smooth = np.mean(dx[y+3:y+band, l+3:r-3] < 25)
                if smooth < .45:
                    continue
                strength = .31*wall + .24*top + .25*glass + .2*smooth
                out.append((np.array([(l+r+1)/2., y+.5]), d/2., strength))
        result = []
        for p in sorted(out, key=lambda s: -s[2]):
            if not any(np.linalg.norm(p[0]-a[0]) < 3 and abs(p[1]-a[1]) < 3 for a in result):
                result.append(p)
        # A crossing tool can hide a corner. Short runs of consistent
        # translucent colour still delimit the strip below a horizontal lip.
        b, g, r = cv.split(a)
        material = ((self.chroma > 34) & (self.chroma < 110) & (b > 136)
                    & (r > 45) & (r < 185)).astype(np.uint8)
        mat = cv.morphologyEx(material, cv.MORPH_CLOSE, np.ones((1, 5), np.uint8))
        change = (mat[3:] > mat[:-3]).sum(1)
        for y in np.flatnonzero(change > w*.032)+3:
            for x, stop in np.flatnonzero(np.diff(np.r_[0, mat[y], 0])).reshape(-1, 2):
                if not .035*w < stop-x < .27*w or y+band >= h:
                    continue
                if mat[y-3, x:stop].mean() > .47 or mat[y:y+4, x:stop].mean() < .8:
                    continue
                wall = min(col[y:y+band, max(0, q-1):q+2].max(1).mean() for q in (x, stop))
                if wall < .6 or not self.inside_roi(((x+stop)/2, y)):
                    continue
                entry = (np.array([(x+stop)*.5, float(y)]), (stop-x)/2., .86+.12*wall)
                if not any(np.linalg.norm(entry[0]-a[0]) < 3 and abs(entry[1]-a[1]) < 3 for a in result):
                    result.insert(0, entry)
        return result[:24]


def _size_at(cam, xyz, radius_px):
    depth = (xyz - cam.eye) @ cam.R[2]
    return radius_px * depth/cam.K[0, 0]


def _compatible(a, b, left, right):
    """Batch closest-ray midpoints to cull impossible seed combinations.

    The intersection of two rays in least squares is the midpoint of their
    common perpendicular. Keep a numerical guard band around the scalar
    triangulation limits. The original solver still checks every survivor.
    """
    if len(left)*len(right) < 25:
        return product(left, right)
    pa, pb = [np.array([s[0] for s in seq]) for seq in (left, right)]
    u, v = rays(a, pa), rays(b, pb)
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    dot = u @ v.T
    denom = 1.-dot**2
    baseline = b.eye-a.eye
    ru, rv = (u@baseline)[:, None], (v@baseline)[None, :]
    da = (ru-dot*rv)/np.maximum(denom, 1e-9)
    db = (dot*ru-rv)/np.maximum(denom, 1e-9)
    xyz = (a.eye+b.eye+da[..., None]*u[:, None]+db[..., None]*v[None, :])*.5
    ia, ib = np.nonzero((denom > .139**2) & (xyz[..., 2] > 14.) & (xyz[..., 2] < 321.))
    if not len(ia):
        return ()
    points = xyz[ia, ib]
    keep = ((np.linalg.norm(a.project(points)-pa[ia], axis=1) <= 6.01) &
            (np.linalg.norm(b.project(points)-pb[ib], axis=1) <= 6.01))
    return ((left[i], right[j]) for i, j in zip(ia[keep], ib[keep]))


def _seed_pairs(evidence, cams, seeds, lateral=False, interior=False):
    hypotheses = []
    for a, b in combinations(seeds, 2):
        for pa, pb in _compatible(cams[a], cams[b], seeds[a], seeds[b]):
            cross = triangulate(cams, {a: pa[0], b: pb[0]})
            if cross is None:
                continue
            xyz, err, sine = cross
            if err > 6 or not 15 < xyz[2] < 320:
                continue
            ra, rb = [_size_at(cams[v], xyz, p[1]) for v, p in ((a, pa), (b, pb))]
            ratio = min(ra, rb)/max(ra, rb)
            if ratio < .62 or not 6 < max(ra, rb) < 110:
                continue
            quality = (min(pa[2], pb[2]) + .4*(pa[2]+pb[2]) + .32*sine
                       + .7*ratio - err*.048)
            if lateral:
                # Prefer an upper, wider rim over a concentric internal edge.
                sample = np.r_[xyz, (ra+rb)*.5][None, :]
                lip = np.mean([_sample(evidence[v].chroma, _rings(cams[v], sample)).mean()
                               for v in (a, b)])
                quality += .0025*xyz[2] + .003*min(ra, rb) - max(0, lip-82)*.011
            else:
                # Centres of truncated disks are biased towards the visible
                # portion. Prefer a full elliptical patch in both images.
                quality += .5*max(evidence[a].tilt, evidence[b].tilt)
                if interior:
                    # Disambiguate a saturated disk and a similarly circular
                    # thread. Both images must support the *same* disk.
                    q = np.r_[xyz, (ra+rb)*.5][None, :]
                    quality += .88*_both(evidence, (a, b), q, True)[0]
            hypotheses.append((quality, (a, b), np.r_[xyz, (ra+rb)*.5], err, sine))
    return sorted(hypotheses, key=lambda x: -x[0])


def _score(ev, models, colour=False):
    u = _rings(ev.cam, models)
    d = _sample(ev.distance, u, 50)
    edge = 1/(1+(d/(1.4*ev.scale))**2)
    if not colour:
        return edge.mean(axis=1)
    # Facing rim (upper silhouette) is strongest where the ring borders
    # background. Sample along the projected normal, not an axis-aligned box.
    center = u.mean(1, keepdims=True)
    delta = u-center
    norm = delta/np.maximum(np.linalg.norm(delta, axis=2, keepdims=True), .1)
    inside, outside = (_sample(ev.support, u + sign*2.2*norm).astype(float) for sign in (-1, 1))
    contrast = np.clip((inside-outside)/32., -1, 1)
    rim = np.clip((inside-30)/40., 0, 1)
    # Viewed from above, the far semicircle is the silhouette of the lip.
    facing = np.einsum("ij,kj->ik", models[:, :2] - ev.cam.eye[:2], UNIT[:, :2])
    factor = np.where(facing > 0, 1., .45)
    return ((.43*edge + .41*contrast + .16*rim)*factor).sum(1)/factor.sum(1)


def _both(ev, pair, models, colour=False):
    scores = np.array([_score(ev[v], models, colour) for v in pair])
    return scores.mean(0)*.7 + scores.min(0)*.3


def _refine(ev, pair, seed, colour=False, steps=(2., 1., .5)):
    """Coordinate pattern search on the common upright axis, lip z and r."""
    offsets = np.array(list(product((-1., 0., 1.), repeat=4)))
    for step in steps:
        q = seed + offsets*step
        q = q[(q[:, 3] > 4) & (q[:, 2] > 4)]
        scores = _both(ev, pair, q, colour)
        j = np.argmax(scores)
        seed, score = q[j], scores[j]
    return seed, float(score)


def _upper_rim(ev, pair, core):
    # The coloured interior only bounds the search from below. Sweep heights
    # independently of diameter, then optimise x,y,z,r together on image edges.
    z, r = np.meshgrid(np.arange(core[2]+max(5, core[3]*.32), min(325, core[2]+165), 2.5),
                       np.arange(core[3]*1.06, core[3]*2.1, 1.5))
    models = np.column_stack((np.tile(core[:2], (z.size, 1)), z.ravel(), r.ravel()))
    if not len(models):
        return None
    scores = _both(ev, pair, models, True)
    return _refine(ev, pair, models[np.argmax(scores)], True)


def _lateral_rim(ev, pair, model):
    # Nearly horizontal views give much better evidence at the tangent walls
    # than at the projected centre of the flat rim.
    def cost(q):
        values = []
        for v in pair:
            e = ev[v]
            uv = _rings(e.cam, q)
            left, right = uv[:, :, 0].min(1), uv[:, :, 0].max(1)
            y = uv[:, :, 1].mean(1)
            x = np.stack((left, right), 1)
            line = np.linspace(.04, .96, 32)
            top = np.stack((left[:, None]+(right-left)[:, None]*line,
                            np.broadcast_to(y[:, None], (len(y), len(line)))), 2)
            sides = np.stack((np.broadcast_to(x[:, :, None], (len(y), 2, len(line))),
                              np.broadcast_to(y[:, None, None]+(right-left)[:, None, None]*line,
                                              (len(y), 2, len(line)))), 3)
            wall = (1/(1+(_sample(e.distance, sides, 40)/1.4)**2)).mean(2).min(1)
            rim = (1/(1+(_sample(e.distance, top, 40)/1.4)**2)).mean(1)
            values.append(.46*rim+.54*wall)
        return np.mean(values, 0)
    offsets = np.array(list(product((-1., 0., 1.), repeat=4)))
    for step in (2., 1., .5):
        q = model + offsets*step
        scores = cost(q) - .012*np.linalg.norm(offsets[:, :2], axis=1)*step
        model = q[np.argmax(scores)]
    return model, float(max(scores))


def _hint_seeds(evidence):
    seeds = {}
    for v, e in evidence.items():
        point = e.hint.get("mouth_center_px")
        radius = e.hint.get("mouth_radius_px")
        if point is None:
            continue
        point = np.asarray(point, float)
        if (point.shape != (2,) or not np.isfinite(point).all()
                or not np.all((0 <= point) & (point < e.cam.size)) or not e.inside_roi(point)):
            continue
        if radius and np.isfinite(radius) and radius > 0:
            seeds[v] = [(point, float(radius), 1.)]
            continue
        # A coarse centre alone constrains a ray. Estimate scale at peaks
        # in the radial edge response, corrected for local foreshortening.
        ray = rays(e.cam, point)[0]
        r = np.arange(6., min(e.cam.size)*.23)
        q = np.column_stack((np.tile(e.cam.eye+ray*500., (len(r), 1)), r*500/e.cam.K[0, 0]))
        values = _score(e, q)
        peaks = [i for i in range(1, len(r)-1) if values[i] > .35
                 and values[i-1] <= values[i] >= values[i+1]]
        seeds[v] = [(point, r[i], float(values[i])) for i in sorted(
            peaks, key=lambda i: -values[i])[:4]]
    return seeds


def _oriented(ev, models):
    """Signed and unsigned radial contrast along an entire projected lip."""
    u = _rings(ev.cam, models)
    t = np.roll(u, 1, 1)-np.roll(u, -1, 1)
    n = t[:, :, ::-1]*[-1, 1]
    n /= np.maximum(np.linalg.norm(n, axis=2, keepdims=True), .001)
    if not hasattr(ev, "gradient"):
        smooth = cv.GaussianBlur(ev.gray, (7, 7), 1.6)
        ev.gradient = [cv.Sobel(smooth, cv.CV_32F, i, 1-i) for i in (1, 0)]
    x, y = [_sample(g, u) for g in ev.gradient]
    dot = (x*n[:, :, 0]+y*n[:, :, 1])/(np.sqrt(x*x+y*y)+8)
    return (dot**2).mean(1)+.23*abs(dot.mean(1))


def _glass_score(ev, pair, q):
    s = np.array([_oriented(ev[v], q) for v in pair])
    return .55*s.mean(0)+.45*s.min(0)


def _clear_rim(ev, cams, prior=None):
    """Achromatic glass. A normalised top circle defines a search frustum.
    The circle may belong to the body, shoulder or lip. Sweep the relative
    heights of both planes, without assigning them any fixed dimensions."""
    top = max(ev, key=lambda v: ev[v].tilt)
    if ev[top].tilt < .65:
        return None
    src = cams[top]
    other = max((v for v in ev if v != top), key=lambda v:
                np.linalg.norm(np.cross(src.R[2], cams[v].R[2])) * np.sqrt(cams[v].K[0, 0]))
    pair = top, other
    if prior is not None:
        # A static camera can remeasure locally, but only on strong current
        # radial evidence in *both* images. A missing contour forces a full search.
        offsets = np.array(list(product((-1., 0., 1.), repeat=4)))
        trial = np.asarray(prior)+offsets*1.5
        weights = _glass_score(ev, pair, trial)
        hit = trial[weights.argmax()]
        if weights.max() > .56 and all(_oriented(ev[v], hit[None, :])[0] > .41 and
                                     ev[v].inside_roi(cams[v].project([hit[:3]])[0]) for v in pair):
            return _match_clear(ev, cams, pair, hit, float(weights.max()))
    circles = ev[top].circles()
    if not circles:
        return None
    def group(center, size):
        return sum(np.linalg.norm(center-q) < size*.55 for q, _ in circles)
    p, r = max(circles, key=lambda c: (group(*c), c[1]))
    if len(circles) > 5 and group(p, r) < 2:
        return None
    ray = rays(src, p)[0]
    if ray[2] > -.2:
        return None
    levels = np.arange(25., min(305., src.eye[2]-1), 5.)
    if not len(levels):
        return None
    z, scale, frac = np.meshgrid(levels, np.linspace(.32, 1.12, 11), np.linspace(.12, 1., 6))
    height = z.ravel()
    dt = (frac.ravel()*height-src.eye[2])/ray[2]
    xyz = src.eye+dt[:, None]*ray
    xyz[:, 2] = height
    radius = scale.ravel()*r*(src.eye[2]-height)/src.K[0, 0]
    q = np.column_stack((xyz, radius))
    q = q[(radius > 6) & (radius < 100)]
    if not len(q):
        return None
    scores = _glass_score(ev, pair, q)
    # Prefer upper edges of a family of concentric rings. Test the same
    # projected radius just below the lip for neck support and above for
    # continuing structure. A shoulder has glass above it, an open lip less.
    ix = np.argpartition(-scores, min(90, len(q)-1))[:90]
    q, scores = q[ix], scores[ix]
    diff = np.zeros_like(scores)
    for delta in (8., 17., 24.):
        shift = np.array([0., 0., delta, 0.])
        diff += _oriented(ev[other], q-shift)-_oriented(ev[other], q+shift)
    rank = scores+.12*diff+.00045*q[:, 2]
    if prior is not None:
        dist = np.linalg.norm((q-prior)/[8, 8, 13, 5], axis=1)
        rank += .16*np.exp(-.5*dist**2)
    model = q[rank.argmax()]
    offsets = np.array(list(product((-1., 0., 1.), repeat=4)))
    for step in (2.5, 1., .5):
        q = model + step*offsets
        scores = _glass_score(ev, pair, q)
        model = q[scores.argmax()]
    quality = float(scores.max())
    if quality < .49:
        return None
    return _match_clear(ev, cams, pair, model, quality)


def _match_clear(ev, cams, pair, model, quality):
    # Independent local image translations of the contour supply two
    # measured rays. Reject inconsistent depth rather than snapping to a slot.
    pixels = {}
    for v in pair:
        e = ev[v]
        center = cams[v].project([model[:3]])[0]
        if not e.inside_roi(center):
            return None
        shifts = np.array(list(product(range(-4, 5), repeat=2)))
        uv = _rings(cams[v], model[None, :]) + shifts[:, None, :]
        d = _sample(e.distance, uv, 30.)
        match = (1/(1+(d/e.scale)**2)).mean(1)-.012*np.linalg.norm(shifts, axis=1)
        if match.max() < .3:
            return None
        pixels[v] = center+shifts[match.argmax()]
    result = triangulate(cams, pixels)
    if not result or result[1] > 4:
        return None
    model[:3] = result[0]
    return pair, model, quality, result[2], "edge-sweep"


def _body_radius(ev, pair, model, z_min):
    """Find longitudinal tangent generators independently of the lip radius.
    Use the coherent lower-wall response to avoid following the inner glare
    of a narrow neck into a much broader transparent body."""
    x, y, z, radius = model
    radii = np.linspace(.75*radius, min(110., 3.6*radius), 56)
    levels = np.linspace(z_min+.08*(z-z_min), z_min+.6*(z-z_min), 20)
    r, h = np.meshgrid(radii, levels)
    scores = []
    for v in pair:
        e = ev[v]
        direction = e.cam.eye[:2] - [x, y]
        distance = np.linalg.norm(direction)
        if distance < radius:
            continue
        theta = np.arctan2(direction[1], direction[0])
        offset = np.arccos(np.clip(r/distance, 0., 1.))
        phi = theta+offset[:, :, None]*[-1., 1.]
        pts = np.stack((x+r[:, :, None]*np.cos(phi), y+r[:, :, None]*np.sin(phi),
                        np.broadcast_to(h[:, :, None], phi.shape)), axis=-1)
        uv = e.cam.project(pts.reshape(-1, 3)).reshape(*phi.shape, 2)
        hit = 1/(1+(_sample(e.distance, uv, 50)/(2*e.scale))**2)
        scores.append(hit.mean(0).min(1))
    if not scores:
        return radius
    s = np.mean(scores, axis=0)
    if s.max() < .38:
        return radius
    return float(radii[np.flatnonzero(s >= .96*s.max())[-1]])


def _envelope(ev, pair, model, colour, z_min=0.):
    """LoDE-style coarse-to-fine horizontal circular cross sections.

    At a body slice, projected tangencies matter more than internal texture.
    Smooth neighbouring samples weakly, but do not force a cylindrical body.
    """
    x, y, z, radius = model
    levels = np.linspace(z_min, z, 11)
    body = radius if colour else _body_radius(ev, pair, model, z_min)
    r = np.interp(levels[:-1], [z_min, z_min+.58*(z-z_min), z_min+.87*(z-z_min), z],
                  [body, body, radius, radius])
    for spread in (.95 if colour else .40, .26, .09):
        trial = r[:, None]+np.linspace(-.52, 1., 15)*spread*radius
        trial = np.clip(trial, radius*.57, max(radius*2.3, body*1.25))
        q = np.column_stack((np.tile([x, y], (trial.size, 1)),
                             np.repeat(levels[:-1], trial.shape[1]), trial.ravel()))
        scores = []
        for name in pair:
            e = ev[name]
            u = _rings(e.cam, q)
            v = q[:, :2]-e.cam.eye[:2]
            # On an upright body, lateral silhouette generators are tangent
            # to the projected circle in the horizontal plane.
            tangent = np.abs(v @ UNIT[:, :2].T + q[:, 3:4])
            ids = np.argpartition(tangent, 6, axis=1)[:, :6]
            sides = u[np.arange(len(u))[:, None], ids]
            hit = (1/(1+(_sample(e.distance, sides, 50)/(1.6*e.scale))**2)).mean(1)
            fg = _sample(e.support, u, 0) if colour else None
            if colour:
                support = (fg > 32).mean(1)
            else:
                support = (1/(1+(_sample(e.distance, u, 50)/(2.5*e.scale))**2)).mean(1)
            scores.append(.6*hit+.4*support)
        s = np.mean(scores, axis=0).reshape(trial.shape)
        prior = np.convolve(np.r_[r[0], r, radius], [.3, .4, .3], mode="valid")
        s -= .48*np.abs(trial-prior[:, None])/radius
        r = trial[np.arange(len(r)), s.argmax(1)]
    r = np.convolve(np.r_[r[1], r, radius], [.25, .5, .25], mode="valid")
    r[0] = r[1]
    return [dict(z_mm=round(float(h), 3), radius_mm=round(float(rad), 3),
                 source="inferred_tabletop" if i == 0 else "inferred_body" if i < len(r)
                 else "observed_mouth")
            for i, (h, rad) in enumerate(zip(levels, np.r_[r, radius]))]


def _projection(cam, model, envelope):
    q = np.array([[*model[:2], layer["z_mm"], layer["radius_mm"]] for layer in envelope])
    slices = _rings(cam, q)
    hull = cv.convexHull(slices.astype(np.float32).reshape(-1, 2)).reshape(-1, 2)
    return slices[-1], hull


def _verify(e, ring, hull, colour):
    """Independent edge-band IoU and robust reprojection in native pixels.

    The measured band comes only from Canny edges in the padded bounding
    box. It is never clipped to or generated from the predicted silhouette.
    Missing image support contributes zero. No refitting in this view.
    """
    h, w = e.edges.shape
    pad = int(np.ceil(6*e.scale))
    x, y, bw, bh = cv.boundingRect(hull.astype(np.float32))
    x0, y0 = max(0, x-pad), max(0, y-pad)
    x1, y1 = min(w, x+bw+pad), min(h, y+bh+pad)
    measured = e.edges[y0:y1, x0:x1]
    if (x1 <= x0 or y1 <= y0 or measured.size < .6*bw*bh or not measured.any()):
        return False, 0., None, 0.
    pred = np.zeros_like(measured)
    cv.polylines(pred, [np.int32(np.rint(p-[x0, y0])) for p in (ring, hull)], True, 255, 1)
    band = max(2, int(np.ceil(e.scale*1.6)))
    kernel = cv.getStructuringElement(cv.MORPH_ELLIPSE, (2*band+1,)*2)
    render = cv.dilate(pred, kernel) > 0
    observed = cv.dilate(measured, kernel) > 0
    iou = np.count_nonzero(render & observed) / max(1, np.count_nonzero(render | observed))
    d = _sample(e.distance, ring, 100.)
    coverage = float(np.mean(d <= 2.5*e.scale))
    # Trim the most distant quartile for partial occlusion. Arc coverage
    # and IoU must also pass, so an isolated edge cannot validate the model.
    pixel_error = float(np.mean(np.sort(d)[:int(.75*len(d))]))
    chromatic = not colour or np.mean(_sample(e.chroma, ring*.78+.22*ring.mean(0)) > 40) >= .26
    # With a partial arc require a consistent inward colour transition,
    # as well as contour agreement. A plain occluder cannot pass this gate.
    contrast = _score_on_ring(e, ring)
    strong = coverage >= .55 and pixel_error <= 3.0*e.scale and iou >= .13
    partial = (colour and contrast >= .22 and coverage >= .40 and
               pixel_error <= 4.5*e.scale and iou >= .15)
    # A broad clear body exposes background clutter inside the bounding
    # rectangle. Require extra support both at the mouth and along the
    # external hull before accepting a lower full-crop edge IoU.
    hull_pixels = np.zeros_like(measured)
    cv.polylines(hull_pixels, [np.int32(np.rint(hull-[x0, y0]))], True, 255, 1)
    body_support = np.count_nonzero((hull_pixels > 0) & observed)/max(1, np.count_nonzero(hull_pixels))
    clear = (not colour and iou >= .09 and coverage >= .78 and
             pixel_error <= 1.35*e.scale and body_support >= .55)
    # Strong geometric agreement also covers clear rims whose coloured
    # interior sits below the lip and therefore outside its projected band.
    complete = coverage >= .9 and iou >= .32 and pixel_error <= 1.25*e.scale and body_support >= .6
    ok = ((strong or partial or clear) and chromatic) or complete
    return bool(ok), round(iou, 4), round(pixel_error, 3), round(coverage, 4)


def _score_on_ring(e, ring):
    center = ring.mean(0)
    n = ring-center
    n /= np.maximum(.01, np.linalg.norm(n, axis=1, keepdims=True))
    a, b = [_sample(e.support, ring+s*n).astype(float) for s in (-2.5, 2.5)]
    return float(np.mean((a-b) > 16))


def _partial_core(ev, cams, cores):
    """If a wall clips an ellipse, search its epipolar arc in the second view.
    Depth is selected by the two images' inward contrast, never the third."""
    best = None
    for a, seeds in cores.items():
        for p, r, fill in seeds:
            if fill < .90:
                continue
            ray = rays(cams[a], p)[0]
            if ray[2] > -.1:
                continue
            t = (np.arange(10., 240., 2.)-cams[a].eye[2])/ray[2]
            q = np.column_stack((cams[a].eye+t[:, None]*ray, r*t/cams[a].K[0, 0]))
            q = q[(q[:, 3] > 5) & (q[:, 3] < 100) & (t > 0)]
            if not len(q):
                continue

            def arc(v):
                uv = _rings(cams[v], q)
                n = uv-uv.mean(1, keepdims=True)
                n /= np.maximum(np.linalg.norm(n, axis=2, keepdims=True), .1)
                inner, outer = [_sample(ev[v].support, uv+sign*3*n).astype(float)
                                for sign in (-1, 1)]
                return ((inner > 120) & (inner-outer > 24)).mean(1)

            main = arc(a)
            for b in ev:
                if a == b:
                    continue
                side = arc(b)
                scores = main*.4+side
                j = scores.argmax()
                if main[j] < .5 or side[j] < .32 or (best and scores[j] <= best[0]):
                    continue
                if not ev[b].inside_roi(cams[b].project([q[j, :3]])[0]):
                    continue
                # Both rays must intersect in front of the optical centres.
                vec = [(q[j, :3]-cams[v].eye) for v in (a, b)]
                sine = np.linalg.norm(np.cross(*[x/np.linalg.norm(x) for x in vec]))
                if sine > .14 and all(x @ cams[v].R[2] > 0 for x, v in zip(vec, (a, b))):
                    best = scores[j], (a, b), q[j], float(sine)
    return best


def _outer_wall_radius(ev, pair, model):
    """Disambiguate thread vs outer lip using measured upper wall tangencies."""
    x, y, z, radius = model
    votes = []
    for v in pair:
        e = ev[v]
        rel = e.cam.eye[:2]-model[:2]
        distance = np.linalg.norm(rel)
        if distance <= 1.5*radius:
            continue
        trial = np.linspace(.85*radius, 1.2*radius, 48)
        angles = np.arctan2(rel[1], rel[0])+np.arccos(trial[:, None]/distance)*[-1., 1.]

        def project(dr):
            radii = (trial+dr)[:, None, None]
            pts = np.stack(np.broadcast_arrays(x+radii*np.cos(angles)[:, :, None],
                y+radii*np.sin(angles)[:, :, None], np.linspace(.1*z, .88*z, 36)), -1)
            return e.cam.project(pts).reshape(len(trial), 2, -1, 2)

        d = _sample(e.distance, project(0.), 50)
        a, b = [_sample(e.support, project(t)).astype(float) for t in (-1.65, 1.65)]
        support = (np.clip((a-b)/30., 0, 1)/(1+(d/1.45)**2)).mean(2)
        for side in support.T:
            if side.max() >= .43:
                votes.append(trial[side.argmax()])
    if len(votes) < 2:
        return radius
    outer = np.median(votes)
    if np.count_nonzero(abs(votes-outer) < .08*radius) < 2:
        return radius
    return max(radius, float(outer))


def _wall_samples(e, models, detailed=False):
    """Current support at two tangencies, the near foot and the far lip.

    Points with decreasing outward chroma must coincide with measured
    edges. A beam edge alone cannot stand in for a missing circular arc.
    """
    x, y, z, r = models.T
    delta = e.cam.eye[:2]-models[:, :2]
    az = np.arctan2(delta[:, 1], delta[:, 0])
    phi = np.arccos(np.clip(r/np.maximum(1., np.linalg.norm(delta, axis=1)), 0., 1.))
    n = 120 if detailed else 15
    h = np.linspace(0., 1., n)
    tangents = np.stack((az-phi, az+phi), 1)
    foot = lip = np.linspace(-np.pi, np.pi, n)
    if not detailed:
        foot, lip = np.linspace(-1.5, 1.5, n), np.linspace(1.5, 2*np.pi-1.5, n)
    theta = np.concatenate((np.repeat(tangents, n, axis=1),
                            az[:, None]+foot, az[:, None]+lip), 1)
    heights = z[:, None]*np.r_[h, h, np.zeros(n), np.ones(n)]
    co, si = np.cos(theta), np.sin(theta)

    def project(dr):
        radius = (r+dr)[:, None]
        pts = np.stack((x[:, None]+radius*co, y[:, None]+radius*si, heights), -1)
        return e.cam.project(pts).reshape(len(models), -1, 2)

    # Radii from annular contrast track the thread. The tangent wall can
    # lie on either side of that thread. A small fixed band covers both.
    inside = _sample(e.support, project(-4.)).astype(float)
    outside = _sample(e.support, project(5.)).astype(float)
    colour = np.clip((inside-outside-8)/35, 0, 1)*np.clip((inside-36)/20, 0, 1)
    dist = _sample(e.distance, project(0.), 99)
    if not detailed:
        return np.mean(colour/(1+(dist/2.)**2), axis=1)
    raw = dist.copy()
    dist = np.minimum.reduce([dist]+[_sample(e.distance, project(dr), 99) for dr in (-1.5, 1.5, 3.)])
    # Exclude weak blue-grey reflections on a flat aluminium carriage.
    hits = ((inside-outside > 20) & (inside > 57) & (dist < 1.5*e.scale)).reshape(4, n)
    counts, runs = [], []
    for row in hits:
        ix = np.flatnonzero(row)
        runs.append(max(map(len, np.split(ix, np.flatnonzero(np.diff(ix) > 2)+1))))
        counts.append(int(row.sum()))
    wall = int(np.argmax(counts[:2]))
    arc = 2+int(np.argmax(counts[2:]))
    ok = (counts[wall] >= .24*n and runs[wall] >= .15*n
          and counts[arc] >= .10*n and runs[arc] >= .09*n)
    supported = raw.reshape(hits.shape)[hits]
    return dict(verified=bool(ok), support=counts, longest_runs=runs,
                supported_error_px=round(float(supported.mean()), 3) if len(supported) else None,
                sample_count_per_curve=n, curves=["wall_a", "wall_b", "foot", "lip"])


def _clipped_rim(ev, cams, shape):
    """Re-localise a partially clipped vessel from current opposing views.

    Search from a recent shape, never an output fallback. Require independent
    continuous wall + arc in both views and a visible upper lip in at least
    one. The held-out camera does not participate in this search.
    """
    pair = tuple(v for v, e in ev.items() if .25 < e.tilt < .94)
    if len(pair) != 2 or shape is None:
        return None
    a, b = pair
    if np.linalg.norm(np.cross(cams[a].R[2], cams[b].R[2])) < .35:
        return None
    q = np.asarray(shape, float)
    span = min(40., q[3])
    grid = np.linspace(-span, span, 23)
    offsets = np.array(list(product(grid, grid)))
    bank = np.column_stack((q[:2]+offsets, np.tile(q[2:], (len(offsets), 1))))
    for step in (None, 1.5, .65):
        if step is not None:
            bank = q+step*np.array(list(product((-1., 0., 1.), repeat=4)))
        scores = np.stack([_wall_samples(ev[v], bank) for v in pair])
        joint = scores.mean(0)+.25*scores.min(0)
        j = int(joint.argmax())
        q = bank[j]
    if scores[:, j].min() < .065 or joint[j] < .26:
        return None
    evidence = [_wall_samples(ev[v], q[None, :], True) for v in pair]
    if not all(a["verified"] for a in evidence) or max(a["longest_runs"][3] for a in evidence) < 8:
        return None
    rays3 = [(q[:3]-cams[v].eye) for v in pair]
    sine = np.linalg.norm(np.cross(*[x/np.linalg.norm(x) for x in rays3]))
    if sine <= .2 or any(vec@cams[v].R[2] <= 0 or not ev[v].inside_roi(
            cams[v].project([q[:3]])[0]) for vec, v in zip(rays3, pair)):
        return None
    return pair, q, float(joint[j]), float(sine), "clipped-walls"


def _choose(ev, cams, prior):
    hints = _seed_pairs(ev, cams, _hint_seeds(ev))
    if hints:
        _, pair, seed, _, sine = hints[0]
        q, score = _refine(ev, pair, seed)
        if score > .56:
            return pair, q, score, sine, "hint-and-edges"
    lateral_views = [v for v, e in ev.items() if e.tilt < .19]
    if len(lateral_views) >= 2:
        flat = {v: ev[v].lateral() for v in lateral_views}
        pairs = _seed_pairs(ev, cams, flat, lateral=True)
        if pairs and pairs[0][0] > 2.68:
            _, pair, seed, _, sine = pairs[0]
            q, score = _lateral_rim(ev, pair, seed)
            if score > .70:
                return pair, q, score, sine, "tangent-walls"
        return None
    if prior is not None:
        return _clear_rim(ev, cams, prior)
    cores = {v: e.cores() for v, e in ev.items()}
    pairs = _seed_pairs(ev, cams, cores, interior=True)
    if pairs and pairs[0][0] > 2.95 and pairs[0][3] <= 2.:
        _, pair, seed, _, sine = pairs[0]
        rim = _upper_rim(ev, pair, seed)
        if rim and rim[1] > .46:
            return pair, *rim, sine, "annular-contrast"
    part = _partial_core(ev, cams, cores)
    if part:
        _, pair, seed, sine = part
        rim = _upper_rim(ev, pair, seed)
        if rim and rim[1] > .46:
            return pair, *rim, sine, "annular-contrast"
    return _clear_rim(ev, cams, prior)


def estimate_bottle_lode(images, cams, perception=None, *, prior=None, shape=None, z_min=0., auxiliary=None):
    """Freeze a two-view fit, then test independent images without refitting.

    prior is an optional temporal proposal [x, y, z, r] for clear glass.
    It can only rank candidates measured again in the current pair.
    """
    perception = perception or {}
    occlusion = perception.get("occlusion", {})
    hints = perception.get("bottle", {}).get("views", {})
    if occlusion.get("status") == "occluded" or occlusion.get("hand_detected"):
        return empty_bottle("occluded", "occlusion_reported")
    hidden = set(occlusion.get("affected_views", []))
    ev = {v: Evidence(images[v], cams[v], hints.get(v, {})) for v in VIEWS
          if v in cams and v not in hidden and hints.get(v, {}).get("visible") is not False
          and isinstance(images.get(v), np.ndarray) and images[v].dtype == np.uint8
          and images[v].shape == (*cams[v].size[::-1], 3)}
    if len(ev) < 2:
        return empty_bottle(reason="need_two_calibrated_views")
    choice = _choose(ev, cams, prior)
    if choice is None and shape is not None:
        choice = _clipped_rim(ev, cams, shape)
    if choice is None:
        return empty_bottle()
    pair, q, score, sine, method = choice
    if not np.isfinite(q).all() or q[2] <= z_min or q[3] <= 0:
        return empty_bottle(reason="invalid_geometry")
    colour = method in ("tangent-walls", "annular-contrast", "clipped-walls")
    measured_arc = q.copy()
    if method == "annular-contrast":
        q[3] = _outer_wall_radius(ev, pair, q)
    envelope = _envelope(ev, pair, q, colour, z_min)
    third = next(v for v in VIEWS if v not in pair)
    bottle = empty_bottle("candidate")
    ok, iou, error, coverage = False, None, None, None
    for v in cams:
        ring, hull = _projection(cams[v], q, envelope)
        bottle["overlays_px"][v] = {"ring_px": ring.round(2).tolist(),
                                    "envelope_px": hull.astype(float).round(2).tolist()}
        if v == third and v in ev:
            # The original, independently fitted thread is the strongest
            # contrast edge. The outer diameter has its own wall measurement.
            thread = _rings(cams[v], measured_arc[None])[0]
            ok, iou, error, coverage = _verify(ev[v], thread, hull, colour)
            if measured_arc[3] != q[3]:
                bottle["reconstruction"]["contrast_radius_mm"] = round(float(measured_arc[3]), 3)
    verification = "ring_and_envelope" if ok else "insufficient"
    if not ok and colour and third in ev and .25 < ev[third].tilt < .94:
        test = _wall_samples(ev[third], q[None, :], True)
        bottle["reconstruction"]["wall_evidence"] = test
        if test["verified"]:
            ok = True
            verification = "tangent_and_arc"
    if auxiliary is not None:
        # Optional additional camera in the controlled rig experiment only.
        # It cannot generate/rank/adjust the two-view hypothesis or a tip.
        image, camera = auxiliary
        if (image.shape != (*camera.size[::-1], 3) or image.dtype != np.uint8
                or any(np.linalg.norm(c.eye-camera.eye) < 1. for c in cams.values())):
            raise ValueError("invalid auxiliary observation")
        e = Evidence(image, camera, {})
        ring, hull = _projection(camera, q, envelope)
        check = _verify(e, _rings(camera, measured_arc[None])[0], hull, colour)
        partial = _wall_samples(e, q[None], True) if colour and .25 < e.tilt < .94 else None
        passed = check[0] or bool(partial and partial["verified"])
        bottle["reconstruction"]["independent_checks"] = {
            third: dict(verified=ok, iou=iou, error_px=error, coverage=coverage),
            "aux_side": dict(verified=passed, iou=check[1], error_px=check[2],
                             coverage=check[3], wall_evidence=partial)}
        if not ok and passed:
            third, ok = "aux_side", True
            _, iou, error, coverage = check
            test = partial
            verification = "ring_and_envelope" if check[0] else "tangent_and_arc"
            if partial:
                bottle["reconstruction"]["wall_evidence"] = partial
            bottle["overlays_px"][third] = dict(ring_px=ring.round(2).tolist(),
                                                 envelope_px=hull.round(2).tolist())
    if method == "clipped-walls":
        bottle["reconstruction"]["primary_wall_evidence"] = {
            v: _wall_samples(ev[v], q[None], True) for v in pair}
    bottle["reconstruction"]["verification_method"] = verification
    # Pixel sensitivity and ray intersection angle give a conservative
    # working uncertainty, not a surveyed confidence interval.
    pitch = max(np.linalg.norm(q[:3]-cams[v].eye)/min(cams[v].K.diagonal()[:2]) for v in pair)
    residual = max(2.5, test["supported_error_px"]) if verification == "tangent_and_arc" else error or 0.
    sigma = pitch * max(1.5, (1-score)*6., residual) / sine
    if not ok:
        envelope[-1]["source"] = "inferred_mouth"
    bottle.update(status="observed" if ok else "candidate", mouth_center_mm=q[:3].round(3).tolist(),
                  outer_diameter_mm=round(float(2*q[3]), 3), height_mm=round(float(q[2]-z_min), 3),
                  envelope_profile_mm=envelope,
                  uncertainty_mm=dict(xy=round(float(sigma), 3), z=round(float(1.35*sigma), 3),
                                      diameter=round(float(2*sigma), 3)))
    bottle["reconstruction"].update(primary_views=list(pair), verification_view=third,
                                    third_view_verified=ok, third_view_reproj_px=error,
                                    third_view_iou=iou, virtual_render_iou=None,
                                    ring_coverage=coverage, method=method,
                                    primary_score=round(float(score)/(1.23 if method == "edge-sweep" else 1.), 4),
                                    reason=None if ok else "independent_view_insufficient")
    return bottle
