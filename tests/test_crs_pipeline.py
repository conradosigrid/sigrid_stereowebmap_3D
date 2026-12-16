import importlib
import math
import sys
import types
import unittest
from pathlib import Path

from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsExpression, QgsExpressionContext, QgsFeature, QgsGeometry, QgsPoint,
    QgsGeometryGeneratorSymbolLayer, QgsMapRendererSequentialJob, QgsMapSettings,
    QgsMarkerSymbol, QgsPointXY, QgsProject, QgsRectangle, QgsSingleSymbolRenderer,
    QgsSymbol, QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtCore import QByteArray, QPoint, QSize
from qgis.PyQt.QtGui import QColor


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "_swm_crs_tests"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
Canvas = importlib.import_module(f"{PACKAGE}.canvas").QgsSgdSwmCanvas


class CrsPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QgsApplication.instance() or QgsApplication([], False)
        cls.app.initQgis()

    def setUp(self):
        self.flight = QgsCoordinateReferenceSystem("EPSG:25830")
        self.output = QgsCoordinateReferenceSystem("EPSG:3857")
        self.main = QgsMapCanvas()
        self.main.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:25829"))
        self.canvas = Canvas(True, self.main)
        self.canvas.setDestinationCrs(self.output)
        self.canvas.layer_swm = types.SimpleNamespace(crs=lambda: self.output)
        self.canvas._is_stereo_projection_active = lambda: True
        self.canvas._update_z_text_world_anchor = lambda: None
        self.canvas.schedule_limits_update = lambda: None
        self.perspective = "0;0;500000;4500000;1000;100;1;0;0;0;1;0;0;0;1"
        self.projective = "0;0;8;0;500000;0;8;4500000;0;0"
        self.load_headers("EPSG:25830")

    def tearDown(self):
        self.canvas.set_canvas_items_sync_enabled(False)
        self.canvas.deleteLater()
        self.main.deleteLater()

    def load_headers(self, crs):
        headers = {
            b"sigrid_crssrc": crs,
            b"sigrid_phttransworld3dtophoto": self.perspective,
            b"sigrid_phttransphototocanvas": self.projective,
        }
        reply = types.SimpleNamespace(
            rawHeader=lambda name: QByteArray(headers.get(name.lower(), "").encode())
        )
        self.canvas.update_data_from_wms_header(reply)

    def test_split_layout_holds_previous_frame_until_render_finishes(self):
        self.canvas.parent = types.SimpleNamespace(stereo_id=3)
        self.canvas.show()
        self.app.processEvents()

        self.canvas.renderStarting.emit()
        self.assertTrue(self.canvas._render_hold_overlay.isVisible())

        self.canvas.mapCanvasRefreshed.emit()
        self.assertFalse(self.canvas._render_hold_overlay.isVisible())

    def convert(self, point, source, target):
        return QgsCoordinateTransform(source, target, QgsProject.instance()).transform(point)

    def assertPoint(self, actual, expected, tolerance=1e-5):
        self.assertLessEqual(math.hypot(actual.x() - expected.x(), actual.y() - expected.y()), tolerance)

    def test_header_defines_world_crs(self):
        self.assertEqual(self.canvas._get_world_crs(), self.flight)

    def test_numeric_epsg_header(self):
        self.load_headers("25830")
        self.assertEqual(self.canvas._get_world_crs(), self.flight)

    def test_expression_without_model_is_unmodified(self):
        self.canvas.trf_wld2prp = None
        layer = QgsVectorLayer("PointZ?crs=EPSG:25829", "source", "memory")
        self.assertEqual(self.canvas._build_current_geometry_expression(layer), "$geometry")

    def test_vector_expression_crs_combinations(self):
        for source_id in ("EPSG:25829", "EPSG:25830", "EPSG:3857"):
            for output_id in ("EPSG:25830", "EPSG:3857"):
                with self.subTest(source=source_id, output=output_id):
                    self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem(output_id))
                    source = QgsCoordinateReferenceSystem(source_id)
                    layer = QgsVectorLayer(f"PointZ?crs={source_id}", "source", "memory")
                    xy = self.convert(QgsPointXY(500120, 4500060), self.flight, source)
                    feature = QgsFeature()
                    feature.setGeometry(QgsGeometry(QgsPoint(xy.x(), xy.y(), 400)))
                    context = QgsExpressionContext()
                    context.setFeature(feature)
                    expression = QgsExpression(self.canvas._build_current_geometry_expression(layer))
                    result = expression.evaluate(context)
                    self.assertFalse(expression.hasEvalError(), expression.evalErrorString())
                    expected = self.convert(QgsPointXY(500160, 4500080), self.flight, source)
                    self.assertPoint(result.asPoint(), expected)

    def test_interactive_projection_to_output(self):
        actual = self.canvas._project_world_point_with_expression_math(500120, 4500060, 400)
        expected = self.convert(QgsPointXY(500160, 4500080), self.flight, self.output)
        self.assertPoint(actual, expected)

    def test_rubber_band_projection_to_output(self):
        geometry = QgsGeometry(QgsPoint(500120, 4500060, 400))
        self.canvas._resolve_rubber_band_vertex_z = lambda rb, index, z: z
        actual = self.canvas._transform_geometry(geometry, None)
        expected = self.convert(QgsPointXY(500160, 4500080), self.flight, self.output)
        self.assertPoint(actual.asPoint(), expected)

    def test_same_crs_projection_is_unchanged(self):
        self.canvas.setDestinationCrs(self.flight)
        actual = self.canvas._project_world_point_with_expression_math(500120, 4500060, 400)
        self.assertPoint(actual, QgsPointXY(500160, 4500080))

    def test_cursor_is_positioned_in_output_crs(self):
        self.canvas.parent = types.SimpleNamespace(z_cursor=400)
        self.canvas.isVisible = lambda: True
        self.main.mouseLastXY = lambda: QPoint(200, 150)
        xy = self.convert(QgsPointXY(500120, 4500060), self.flight,
                          self.main.mapSettings().destinationCrs())
        self.main.setExtent(QgsRectangle(xy.x() - 100, xy.y() - 100, xy.x() + 100, xy.y() + 100))
        source = self.main.getCoordinateTransform().toMapCoordinates(self.main.mouseLastXY())
        world = self.canvas._reproject_point_to_world(source)
        plane = self.canvas.trf_wld2prp.execute_wrl2prp(QgsPoint(world.x(), world.y(), 400))
        self.canvas.update_cursor()
        expected = self.convert(plane, self.flight, self.output)
        self.assertPoint(self.canvas.cursor_marker.center(), expected)
        self.assertPoint(self.canvas.cursor_marker_inner.center(), expected)

    def test_z_label_anchor_inverse_uses_flight_coordinates(self):
        self.canvas.parent = types.SimpleNamespace(_z_proj_plane=400)
        center = self.convert(QgsPointXY(500160, 4500080), self.flight, self.output)
        self.canvas.setExtent(QgsRectangle(center.x() - 100, center.y() - 100,
                                           center.x() + 100, center.y() + 100))
        x, y = self.canvas._z_text_insertion_pixel()
        output_anchor = self.canvas.getCoordinateTransform().toMapCoordinates(x, y)
        plane = self.convert(output_anchor, self.output, self.flight)
        expected = self.canvas.trf_wld2prp.execute_prp2wrl_at_z(plane, 400)
        Canvas._update_z_text_world_anchor(self.canvas)
        self.assertPoint(self.canvas._z_text_world_anchor_xy, expected)

    def test_temporary_geometry_preserves_parts_in_output_crs(self):
        wkts = (
            "LINESTRING Z (500120 4500060 400, 500240 4500120 400)",
            "MULTILINESTRING Z ((500120 4500060 400, 500240 4500120 400), "
            "(500360 4500180 400, 500480 4500240 400))",
            "POLYGON Z ((500120 4500060 400, 500240 4500060 400, "
            "500240 4500120 400, 500120 4500060 400))",
        )
        self.canvas._resolve_rubber_band_vertex_z = lambda rb, index, z: 400
        for wkt in wkts:
            with self.subTest(geometry=wkt):
                geometry = QgsGeometry.fromWkt(wkt)
                actual = self.canvas._transform_geometry(geometry, None)
                self.assertEqual(actual.isMultipart(), geometry.isMultipart())
                vertices = list(geometry.vertices())
                actual_vertices = list(actual.vertices())
                self.assertEqual(len(actual_vertices), len(vertices))
                for source, projected in zip(vertices, actual_vertices):
                    plane = self.canvas.trf_wld2prp.execute_wrl2prp(source)
                    self.assertPoint(projected, self.convert(plane, self.flight, self.output))

    def test_main_canvas_point_to_flight(self):
        flight_point = QgsPointXY(500120, 4500060)
        source_point = self.convert(flight_point, self.flight, self.main.mapSettings().destinationCrs())
        self.assertPoint(self.canvas._reproject_point_to_world(source_point), flight_point)

    def test_projection_inverse_round_trip(self):
        plane = QgsPointXY(500160, 4500080)
        canvas_point = self.canvas._reproject_projection_point(plane)
        recovered_plane = self.canvas._reproject_projection_point(canvas_point, reverse=True)
        recovered_world = self.canvas.trf_wld2prp.execute_prp2wrl_at_z(recovered_plane, 400)
        self.assertPoint(recovered_world, QgsPointXY(500120, 4500060))

    def test_geometry_reprojection_preserves_z(self):
        source_crs = self.main.mapSettings().destinationCrs()
        xy = self.convert(QgsPointXY(500120, 4500060), self.flight, source_crs)
        geometry = QgsGeometry(QgsPoint(xy.x(), xy.y(), 400))
        world = self.canvas._reproject_geometry_to_world(geometry)
        self.assertPoint(world.asPoint(), QgsPointXY(500120, 4500060))
        self.assertEqual(world.vertexAt(0).z(), 400)

    def test_inactive_projection_uses_output_crs(self):
        self.canvas._is_stereo_projection_active = lambda: False
        self.assertEqual(self.canvas._get_world_crs(), self.output)
        layer = QgsVectorLayer("PointZ?crs=EPSG:25829", "source", "memory")
        self.assertEqual(self.canvas._build_current_geometry_expression(layer), "$geometry")

    def test_viewport_limits_are_in_output_crs(self):
        self.canvas.parent = types.SimpleNamespace(_z_proj_plane=400)
        xy = self.convert(QgsPointXY(500120, 4500060), self.flight,
                          self.main.mapSettings().destinationCrs())
        self.main.setExtent(QgsRectangle(xy.x() - 100, xy.y() - 100, xy.x() + 100, xy.y() + 100))
        actual = self.canvas._main_canvas_limits_polygon()
        self.assertEqual(len(actual), 5)
        source_corner = self.main.getCoordinateTransform().toMapCoordinates(0, 0)
        world = self.canvas._reproject_point_to_world(source_corner)
        plane = self.canvas.trf_wld2prp.execute_wrl2prp(QgsPoint(world.x(), world.y(), 400))
        self.assertPoint(actual[0], self.convert(plane, self.flight, self.output))
        self.assertPoint(actual[-1], actual[0])

    def test_rendered_vector_is_at_projected_output_position(self):
        layer = QgsVectorLayer("PointZ?crs=EPSG:25829", "source", "memory")
        source_crs = layer.crs()
        xy = self.convert(QgsPointXY(500120, 4500060), self.flight, source_crs)
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry(QgsPoint(xy.x(), xy.y(), 400)))
        layer.dataProvider().addFeatures([feature])
        layer.updateExtents()
        generator = QgsGeometryGeneratorSymbolLayer.create({
            "geometryModifier": self.canvas._build_current_geometry_expression(layer)
        })
        generator.setSubSymbol(QgsMarkerSymbol.createSimple({"name": "circle", "color": "red", "size": "2"}))
        symbol = QgsSymbol.defaultSymbol(layer.geometryType())
        symbol.changeSymbolLayer(0, generator)
        layer.setRenderer(QgsSingleSymbolRenderer(symbol))
        expected = self.convert(QgsPointXY(500160, 4500080), self.flight, self.output)
        settings = QgsMapSettings()
        settings.setDestinationCrs(self.output)
        settings.setLayers([layer])
        settings.setOutputSize(QSize(401, 401))
        settings.setExtent(QgsRectangle(expected.x() - 300, expected.y() - 300,
                                        expected.x() + 300, expected.y() + 300))
        settings.setBackgroundColor(QColor("white"))
        job = QgsMapRendererSequentialJob(settings)
        job.start()
        job.waitForFinished()
        pixel = job.renderedImage().pixelColor(200, 200)
        self.assertGreater(pixel.red(), 200)
        self.assertLess(pixel.green(), 50)
        self.assertLess(pixel.blue(), 50)

    def test_missing_or_invalid_header_discards_stale_model(self):
        for value in ("", "not-a-crs"):
            with self.subTest(header=value):
                self.load_headers("EPSG:25830")
                self.load_headers(value)
                self.assertIsNone(self.canvas.trf_wld2prp)


if __name__ == "__main__":
    unittest.main()
