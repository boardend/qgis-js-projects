"""
Generate the "Network-*" test projects in ./test (one small project per
network layer type / QGIS data provider).

Run headless with the QGIS version qgis-js is built against (4.4.0):

    docker run --rm --network host -u $UID -e HOME=/tmp -e QT_QPA_PLATFORM=offscreen \
      -v "$PWD":/work -w /work qgis/qgis:4.4.0-resolute \
      python3 .scripts/create_network_projects.py [--render /work/renders] [--only WMS,XYZ]

Each project is written to "test/Network <Provider> <Dataset>/network-<provider>-<dataset>.qgs".
With --render, a PNG of every project's default view is written to the given
directory (useful to check that the endpoints still answer).
"""

import argparse
import os
import sys
from dataclasses import dataclass
from typing import Callable

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDataSourceUri,
    QgsFillSymbol,
    QgsHillshadeRenderer,
    QgsMapLayer,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsMarkerSymbol,
    QgsPointCloudLayer,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
    QgsVectorTileLayer,
)
from qgis.PyQt.QtCore import QEventLoop, QSize, QTimer
from qgis.PyQt.QtGui import QColor

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(REPO, "test")

WGS84 = "EPSG:4326"


def crs(authid: str) -> QgsCoordinateReferenceSystem:
    c = QgsCoordinateReferenceSystem(authid)
    if not c.isValid():
        raise ValueError(f"invalid CRS {authid}")
    return c


def encoded(params: dict) -> str:
    """URI in the '&key=value' (URL-encoded) style used by wms/vectortile."""
    uri = QgsDataSourceUri()
    for k, v in params.items():
        uri.setParam(k, str(v))
    return bytes(uri.encodedUri()).decode()


# ---------------------------------------------------------------------------
# Layer factories
# ---------------------------------------------------------------------------


def wms_terrestris() -> QgsMapLayer:
    # WMS 1.3.0 in EPSG:4326 -> lat/lon axis order in the GetMap BBOX
    return QgsRasterLayer(
        encoded(
            {
                "crs": "EPSG:4326",
                "dpiMode": 7,
                "format": "image/png",
                "layers": "OSM-WMS",
                "styles": "",
                "url": "https://ows.terrestris.de/osm/service",
            }
        ),
        "OSM-WMS (terrestris)",
        "wms",
    )


def wmts_swisstopo() -> QgsMapLayer:
    # WMTS with a non Web-Mercator tile matrix set (2056_27) and a Time dimension
    return QgsRasterLayer(
        encoded(
            {
                "crs": "EPSG:2056",
                "dpiMode": 7,
                "format": "image/jpeg",
                "layers": "ch.swisstopo.pixelkarte-farbe",
                "styles": "ch.swisstopo.pixelkarte-farbe",
                "tileMatrixSet": "2056_27",
                "tileDimensions": "Time=current",
                "url": "https://wmts.geo.admin.ch/EPSG/2056/1.0.0/WMTSCapabilities.xml",
            }
        ),
        "Pixelkarte farbig (swisstopo)",
        "wms",
    )


def xyz_osm() -> QgsMapLayer:
    # Note: OSM tile usage policy - manual testing only, no automated load
    return QgsRasterLayer(
        encoded(
            {
                "type": "xyz",
                "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                "zmin": 0,
                "zmax": 19,
            }
        ),
        "OpenStreetMap",
        "wms",
    )


def vectortile_versatiles() -> QgsMapLayer:
    layer = QgsVectorTileLayer(
        encoded(
            {
                "type": "xyz",
                "url": "https://tiles.versatiles.org/tiles/osm/{z}/{x}/{y}",
                "zmin": 0,
                "zmax": 14,
                "styleUrl": "https://tiles.versatiles.org/assets/styles/colorful/style.json",
            }
        ),
        "VersaTiles OSM (colorful)",
    )
    if layer.isValid():
        # converts the MapLibre GL style (incl. sprites) into QGIS symbology
        msg, ok = layer.loadDefaultStyle()
        if not ok:
            print(f"    WARNING: vector tile style not loaded: {msg}")
    return layer


def wfs_hamburg_trees() -> QgsMapLayer:
    uri = QgsDataSourceUri()
    uri.setParam("url", "https://geodienste.hamburg.de/HH_WFS_Strassenbaumkataster")
    uri.setParam("typename", "de.hh.up:strassenbaumkataster")
    uri.setParam("version", "2.0.0")
    uri.setParam("srsname", "EPSG:25832")
    uri.setParam("pagingEnabled", "true")
    uri.setParam("restrictToRequestBBOX", "1")  # only fetch the visible BBOX
    layer = QgsVectorLayer(uri.uri(False), "Strassenbaumkataster (Hamburg)", "WFS")
    symbol = QgsMarkerSymbol.createSimple(
        {"name": "circle", "color": "46,139,87,200", "outline_style": "no", "size": "1.6"}
    )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    return layer


def oapif_vineyards() -> QgsMapLayer:
    uri = QgsDataSourceUri()
    uri.setParam("url", "https://demo.ldproxy.net/vineyards")
    uri.setParam("typename", "vineyards")
    uri.setParam("restrictToRequestBBOX", "1")
    layer = QgsVectorLayer(uri.uri(False), "Vineyards (ldproxy)", "OAPIF")
    symbol = QgsFillSymbol.createSimple(
        {"color": "142,68,173,120", "outline_color": "91,44,111", "outline_width": "0.2"}
    )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    return layer


def arcgis_featureserver_countries() -> QgsMapLayer:
    uri = QgsDataSourceUri()
    uri.setParam(
        "url",
        "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/"
        "World_Countries_(Generalized)/FeatureServer/0",
    )
    uri.setParam("crs", "EPSG:3857")
    layer = QgsVectorLayer(uri.uri(False), "World Countries (Esri)", "arcgisfeatureserver")
    # the service sets minScale 1:150M, which would hide the layer at its full extent
    layer.setScaleBasedVisibility(False)
    symbol = QgsFillSymbol.createSimple(
        {"color": "241,196,15,160", "outline_color": "120,90,0", "outline_width": "0.2"}
    )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    return layer


def arcgis_mapserver_usa() -> QgsMapLayer:
    uri = QgsDataSourceUri()
    uri.setParam("url", "https://sampleserver6.arcgisonline.com/arcgis/rest/services/USA/MapServer")
    uri.setParam("layer", "")  # whole service (all sublayers)
    uri.setParam("crs", "EPSG:4326")
    uri.setParam("format", "PNG32")
    return QgsRasterLayer(uri.uri(False), "USA (Esri sample server)", "arcgismapserver")


def wcs_pdok_ahn() -> QgsMapLayer:
    # Netherlands elevation (AHN, 0.5 m DTM). The BKG DGM200 WCS was tried first, but
    # its DescribeCoverage rejects the coverage name advertised in its own capabilities.
    layer = QgsRasterLayer(
        encoded(
            {
                "cache": "PreferNetwork",
                "version": "1.0.0",
                "identifier": "dtm_05m",
                "url": "https://service.pdok.nl/rws/ahn/wcs/v1_0",
            }
        ),
        "AHN DTM 0.5 m (PDOK)",
        "wcs",
    )
    if layer.isValid():
        hs = QgsHillshadeRenderer(layer.dataProvider(), 1, 315, 45)
        hs.setZFactor(3)
        hs.setMultiDirectional(True)
        layer.setRenderer(hs)
    return layer


def flatgeobuf_us_counties() -> QgsMapLayer:
    layer = QgsVectorLayer(
        "/vsicurl/https://flatgeobuf.org/test/data/UScounties.fgb", "US Counties", "ogr"
    )
    symbol = QgsFillSymbol.createSimple(
        {"color": "52,152,219,60", "outline_color": "31,97,141", "outline_width": "0.3"}
    )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    return layer


def cog_sentinel2() -> QgsMapLayer:
    # Sentinel-2 L2A true colour (TCI) tile 36QWD, HTTP range reads via /vsicurl/
    return QgsRasterLayer(
        "/vsicurl/https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/"
        "36/Q/WD/2020/7/S2A_36QWD_20200701_0_L2A/TCI.tif",
        "Sentinel-2 TCI (36QWD, 2020-07-01)",
        "gdal",
    )


def cog_swisstopo_pk25() -> QgsMapLayer:
    # swisstopo national map 1:25'000, sheet 1194, HTTP range reads via /vsicurl/
    return QgsRasterLayer(
        "/vsicurl/https://data.geo.admin.ch/ch.swisstopo.pixelkarte-farbe-pk25.noscale/"
        "swiss-map-raster25_2014_1194/swiss-map-raster25_2014_1194_krel_1.25_2056.tif",
        "swiss-map-raster25 2014 sheet 1194",
        "gdal",
    )


def copc_autzen() -> QgsMapLayer:
    return QgsPointCloudLayer(
        "https://s3.amazonaws.com/hobu-lidar/autzen-classified.copc.laz",
        "Autzen (COPC)",
        "copc",
    )


# ---------------------------------------------------------------------------
# Project definitions
# ---------------------------------------------------------------------------


@dataclass
class Project:
    folder: str  # Network-<Provider>-<Dataset>: file name; the folder uses spaces
    title: str
    crs: str  # project CRS
    layer: Callable[[], QgsMapLayer]
    view: tuple | None = None  # (xmin, ymin, xmax, ymax) default view ...
    view_crs: str = WGS84  # ... in this CRS; None -> layer extent


PROJECTS = [
    Project("Network-WMS-TerrestrisOSM", "WMS 1.3.0 (terrestris OSM-WMS), EPSG:4326",
            "EPSG:4326", wms_terrestris, (9.85, 53.50, 10.15, 53.62)),
    Project("Network-WMTS-SwisstopoPixelkarte", "WMTS (swisstopo Pixelkarte), EPSG:2056 tile matrix",
            "EPSG:2056", wmts_swisstopo, (2595000, 1196000, 2605000, 1203000), "EPSG:2056"),
    Project("Network-XYZ-OpenStreetMap", "XYZ raster tiles (OpenStreetMap), EPSG:3857",
            "EPSG:3857", xyz_osm, (8.48, 47.35, 8.58, 47.40)),
    Project("Network-VectorTile-VersaTiles", "Vector tiles / MVT (VersaTiles OSM), EPSG:3857",
            "EPSG:3857", vectortile_versatiles, (9.93, 53.53, 10.05, 53.57)),
    Project("Network-WFS-HamburgTrees", "WFS 2.0 (Hamburg Strassenbaumkataster), EPSG:25832",
            "EPSG:25832", wfs_hamburg_trees, (565400, 5933200, 566400, 5934000), "EPSG:25832"),
    Project("Network-OAPIF-LdproxyVineyards", "OGC API - Features (ldproxy vineyards), EPSG:3035",
            "EPSG:3035", oapif_vineyards, (7.00, 49.88, 7.12, 49.96)),
    Project("Network-ArcGISFeatureServer-WorldCountries",
            "ArcGIS FeatureServer (World Countries), EPSG:8857 Equal Earth",
            "EPSG:8857", arcgis_featureserver_countries, (-180, -85, 180, 85)),
    Project("Network-ArcGISMapServer-USA", "ArcGIS MapServer (Esri sample USA), EPSG:5070",
            "EPSG:5070", arcgis_mapserver_usa, (-125, 24, -66, 50)),
    Project("Network-WCS-PDOKAHN", "WCS 1.0 (PDOK AHN elevation, hillshade), EPSG:28992",
            "EPSG:28992", wcs_pdok_ahn, (5.80, 50.85, 5.86, 50.88)),
    Project("Network-FlatGeobuf-USCounties", "FlatGeobuf via /vsicurl/ (US counties), EPSG:4269",
            "EPSG:4269", flatgeobuf_us_counties, (-109.1, 36.9, -102.0, 41.1), "EPSG:4269"),
    Project("Network-COG-Sentinel2", "Cloud Optimized GeoTIFF via /vsicurl/ (Sentinel-2), EPSG:32636",
            "EPSG:32636", cog_sentinel2, (558783.5, 1828252.2, 583372.1, 1842770.3), "EPSG:32636"),
    Project("Network-COG-SwisstopoPK25", "Cloud Optimized GeoTIFF via /vsicurl/ (swisstopo PK25), EPSG:2056",
            "EPSG:2056", cog_swisstopo_pk25, (2732229.1, 1179866.8, 2746473.3, 1191750.6), "EPSG:2056"),
    # layer CRS is a compound CRS (Oregon GIC Lambert ft + NAVD88), no EPSG authid
    Project("Network-COPC-Autzen", "COPC point cloud (Autzen), layer CRS",
            "", copc_autzen, None),
]


# ---------------------------------------------------------------------------


def view_extent(p: Project, layer: QgsMapLayer, project_crs) -> QgsRectangle:
    if p.view is None:
        src, rect = layer.crs(), layer.extent()
    else:
        src, rect = crs(p.view_crs), QgsRectangle(*p.view)
    if src == project_crs:
        return rect
    ct = QgsCoordinateTransform(src, project_crs, QgsProject.instance().transformContext())
    ct.setBallparkTransformsAreAppropriate(True)
    return ct.transformBoundingBox(rect)


def render(project: QgsProject, extent: QgsRectangle, png: str) -> None:
    settings = QgsMapSettings()
    settings.setLayers(project.layerTreeRoot().layerOrder())
    settings.setDestinationCrs(project.crs())
    settings.setTransformContext(project.transformContext())
    settings.setOutputSize(QSize(800, 600))
    settings.setBackgroundColor(QColor("white"))
    settings.setExtent(extent)
    def run():
        job = QgsMapRendererParallelJob(settings)
        loop = QEventLoop()
        job.finished.connect(loop.quit)
        job.start()
        loop.exec()
        return job

    job = run()
    if any(isinstance(l, QgsPointCloudLayer) for l in settings.layers()):
        # remote point cloud nodes load asynchronously: wait, then render again
        loop = QEventLoop()
        QTimer.singleShot(10000, loop.quit)
        loop.exec()
        job = run()
    for err in job.errors():
        print(f"    render error: {err.layerID}: {err.message}")
    job.renderedImage().save(png)


def build(p: Project, render_dir: str | None) -> bool:
    print(f"==> {p.folder}")
    project = QgsProject.instance()
    project.clear()

    layer = p.layer()
    if not layer.isValid():
        print(f"    ERROR: layer invalid: {layer.error().summary()}")
        return False

    project_crs = layer.crs() if not p.crs else crs(p.crs)
    project.setCrs(project_crs)
    project.setTitle(p.title)
    project.addMapLayer(layer)

    extent = view_extent(p, layer, project_crs)
    project.viewSettings().setDefaultViewExtent(QgsReferencedRectangle(extent, project_crs))

    # no project style database: otherwise QGIS references it in the .qgs and writes
    # it into a <name>_attachments.zip (not needed, QGIS reads the project fine without)
    project.styleSettings().removeProjectStyle()
    for attached in project.attachedFiles():
        project.removeAttachedFile(attached)

    folder = os.path.join(OUT_DIR, p.folder.replace("-", " "))
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, p.folder.lower() + ".qgs")
    if not project.write(path):
        print(f"    ERROR: could not write {path}: {project.error()}")
        return False
    print(f"    layer CRS {layer.crs().userFriendlyIdentifier()}, "
          f"project CRS {project_crs.userFriendlyIdentifier()}")
    # drop the backup QGIS creates when overwriting, and an empty attachments archive
    attachments = os.path.join(folder, p.folder.lower() + "_attachments.zip")
    for leftover in (path + "~", attachments):
        if os.path.exists(leftover):
            os.remove(leftover)
    print(f"    wrote {os.path.relpath(path, REPO)}")

    if render_dir:
        os.makedirs(render_dir, exist_ok=True)
        png = os.path.join(render_dir, p.folder + ".png")
        render(project, extent, png)
        print(f"    rendered {png}")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--render", metavar="DIR", help="also render a PNG of each project")
    ap.add_argument("--only", help="comma separated substrings of folder names to build")
    args = ap.parse_args()

    app = QgsApplication([], False)
    app.initQgis()
    print(f"QGIS {Qgis.version()}")

    selected = PROJECTS
    if args.only:
        keys = [k.strip().lower() for k in args.only.split(",")]
        selected = [p for p in PROJECTS if any(k in p.folder.lower() for k in keys)]

    failed = [p.folder for p in selected if not build(p, args.render)]
    QgsProject.instance().clear()
    app.exitQgis()

    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    print(f"OK: {len(selected)} project(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
