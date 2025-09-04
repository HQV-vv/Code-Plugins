# === Topo Inspector v0.8.8b — hotfix for QgsSpatialIndex(list) ===
from pathlib import Path
from qgis.core import QgsApplication
from qgis.utils import updateAvailablePlugins, loadPlugin, startPlugin

plugins_dir = Path(QgsApplication.qgisSettingsDirPath()) / "python" / "plugins"
dst = plugins_dir / "TopoInspector"
dst.mkdir(parents=True, exist_ok=True)

(dst / "metadata.txt").write_text("""\
[general]
name=Topo Inspector
qgisMinimumVersion=3.22
qgisMaximumVersion=3.99
description=v0.8.8b: Sửa lỗi QgsSpatialIndex(list) trong Scan; vẫn giữ Scan lỗi, Same-layer 1..n, ULTRA, Erase dưới, Sliver, GAPS, Fill Holes + Snap, Log FULLY COVERED, GPKG.
version=0.8.8b
author=HQV + ChatGPT
category=Vector
icon=icon.png
""", encoding="utf-8")

(dst / "__init__.py").write_text(
    "# -*- coding: utf-8 -*-\n"
    "def classFactory(iface):\n"
    "    from .topo_inspector import TopoInspector\n"
    "    return TopoInspector(iface)\n", encoding="utf-8"
)

(dst / "icon.png").write_bytes(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00@\x00\x00\x00@\x08\x06\x00\x00\x00szz\xf4"
    b"\x00\x00\x00\x19tEXtSoftware\x00TopoInspector v0.8.8b\x9a\x85\x1e\x1c\x00\x00\x00\x0cIDATx\x9cc``\xf8\x0f"
    b"\x00\x01\x05\x00\x01?\x1c\x92\x1c\x00\x00\x00\x00IEND\xaeB`\x82"
)

# --- plugin code (giống 0.8.8a, CHỈ sửa hàm scan: tạo index trống + insertFeature) ---
(dst / "topo_inspector.py").write_text(r'''
# -*- coding: utf-8 -*-
from qgis.PyQt.QtCore import Qt, QVariant
from qgis.PyQt.QtWidgets import (QAction, QDockWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QComboBox, QDoubleSpinBox, QLineEdit, QFileDialog, QCheckBox,
    QMessageBox, QRadioButton, QProgressDialog, QListWidget)
from qgis.core import (QgsProject, QgsWkbTypes, QgsFeature, QgsGeometry, QgsSpatialIndex,
    QgsFields, QgsField, QgsVectorLayer, QgsFeatureRequest, QgsVectorFileWriter, QgsCoordinateTransformContext)
from qgis.utils import iface

def _safe_valid(g):
    try:
        if not g or g.isEmpty():
            return None
        if not g.isGeosValid():
            try:
                g = g.makeValid()
            except Exception:
                try:
                    g = g.buffer(0,1)
                except Exception:
                    return None
        if not g or g.isEmpty():
            return None
        return g
    except Exception:
        return None

def _to_target(geom, wkb):
    if not geom:
        return None
    try:
        if QgsWkbTypes.isMultiType(wkb):
            if geom.isMultipart():
                return geom
            p = geom.asPolygon()
            if p:
                return QgsGeometry.fromMultiPolygonXY([p])
        else:
            if geom.isMultipart():
                mp = geom.asMultiPolygon()
                if mp:
                    parts = [QgsGeometry.fromPolygonXY(p) for p in mp]
                    try:
                        uu = QgsGeometry.unaryUnion(parts)
                    except Exception:
                        uu = None
                    return uu or geom
    except Exception:
        pass
    return geom

class TopoInspector:
    def __init__(self, iface):
        self.iface=iface
        self.action=None
        self.dock=None
        self.ui=None

    def initGui(self):
        self.action = QAction("Topo Inspector", self.iface.mainWindow())
        self.action.triggered.connect(self.show_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu("&Topo Inspector", self.action)

    def unload(self):
        if self.action:
            self.iface.removeToolBarIcon(self.action)
            self.iface.removePluginMenu("&Topo Inspector", self.action)
        if self.dock:
            self.iface.removeDockWidget(self.dock)
            self.dock=None

    def show_dock(self):
        if not self.dock:
            self.dock=QDockWidget("Topo Inspector", self.iface.mainWindow())
            self.ui=_UI(self)
            self.dock.setWidget(self.ui)
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dock)
        self.dock.show()
        self.ui.refresh_layers()

    # ----------------- RUN -----------------
    def build_output(self):
        lyr=self.ui.cur_layer()
        if not lyr:
            QMessageBox.warning(self.iface.mainWindow(),"Topo Inspector","Chưa chọn layer.")
            return
        if lyr.geometryType()==QgsWkbTypes.PolygonGeometry:
            self._run_polys(lyr)
        elif lyr.geometryType()==QgsWkbTypes.LineGeometry:
            self._run_lines(lyr)
        else:
            QMessageBox.information(self.iface.mainWindow(),"Topo Inspector","Chỉ hỗ trợ Polygon/Line.")

    # ----------------- SCAN ----------------
    def scan(self):
        lyr=self.ui.cur_layer()
        if not lyr:
            QMessageBox.warning(self.iface.mainWindow(),"Topo Inspector","Chưa chọn layer.")
            return
        if lyr.geometryType()!=QgsWkbTypes.PolygonGeometry:
            QMessageBox.information(self.iface.mainWindow(),"Scan","Hiện bảng Scan hỗ trợ Polygon.")
            return

        ui=self.ui
        ui.lst.clear()
        area_thr=ui.areaSpin.value()
        ctol=ui.clusterTolSpin.value()
        use_extent=ui.chkUseExtent.isChecked()
        selected_only=ui.chkSelectedOnly.isChecked()

        req=QgsFeatureRequest()
        if use_extent:
            try:
                req.setFilterRect(iface.mapCanvas().extent())
            except Exception:
                pass

        sel=set(lyr.selectedFeatureIds()) if selected_only else set()
        feats=[f for f in lyr.getFeatures(req) if (not sel or f.id() in sel)]

        # --- FIX: tạo SpatialIndex trống rồi insertFeature từng feature (tương thích mọi bản QGIS) ---
        idx=QgsSpatialIndex()
        for f in feats:
            if f.hasGeometry():
                try:
                    idx.insertFeature(f)
                except Exception:
                    pass

        inv=slv=clt=0
        for f in feats:
            g=_safe_valid(f.geometry())
            if g is None:
                ui.lst.addItem(f"INVALID/self-intersection — fid={f.id()}")
                inv+=1
                continue
            if area_thr>0 and g.area()<area_thr:
                ui.lst.addItem(f"Sliver (< area) — fid={f.id()} — area={g.area():.6f}")
                slv+=1
            if ctol>0:
                try:
                    gb=g.buffer(-ctol,1)
                    if (not gb) or gb.isEmpty():
                        ui.lst.addItem(f"Nhỏ hơn cluster tol — fid={f.id()} — tol={ctol}")
                        clt+=1
                except Exception:
                    pass

        # overlaps / contains
        shown=0
        for f in feats:
            g=_safe_valid(f.geometry())
            if g is None:
                continue
            hits=idx.intersects(g.boundingBox())
            for tid in hits:
                if tid<=f.id():
                    continue
                t=None
                for _ft in lyr.getFeatures(QgsFeatureRequest(tid)):
                    t=_ft; break
                if not t or not t.hasGeometry():
                    continue
                gt=_safe_valid(t.geometry())
                if gt is None:
                    continue
                try:
                    inter=g.intersection(gt)
                    if inter and not inter.isEmpty():
                        a=inter.area()
                        if a>0:
                            flag="OVERLAP/CONTAINS"
                            try:
                                if g.contains(gt):
                                    flag=f"CONTAINS (fid {f.id()} ⊃ {t.id()})"
                                elif gt.contains(g):
                                    flag=f"CONTAINS (fid {t.id()} ⊃ {f.id()})"
                                else:
                                    flag="OVERLAP"
                            except Exception:
                                pass
                            ui.lst.addItem(f"{flag} — fids=({f.id()},{t.id()}) — intersect area={a:.6f}")
                            shown+=1
                            if shown>5000:
                                ui.lst.addItem("…(đã đạt giới hạn hiển thị)")
                                break
                except Exception:
                    pass
            if shown>5000:
                break

        ui.lst.addItem(f"— Tổng: INVALID={inv}, Sliver={slv}, <clusterTol={clt}, Pairs_shown={shown}")
        ui.status.setText("Scan xong.")

    # ----------------- POLYGONS (giữ như 0.8.8a) -----------------
    def _run_polys(self, layer):
        ui=self.ui
        do_invalid=ui.chkInvalid.isChecked()
        drop_sliver=ui.chkSliver.isChecked()
        area_thr=ui.areaSpin.value()
        use_overlap=ui.chkOverlap.isChecked()
        use_extent=ui.chkUseExtent.isChecked()
        selected_only=ui.chkSelectedOnly.isChecked()
        to_gpkg=ui.chkToGpkg.isChecked()
        gpkg=ui.txtGpkg.text().strip()
        mode_ultra=ui.chkUltra.isChecked()
        same_top_one=ui.radSameTopSmall.isChecked()
        make_gaps=ui.chkMakeGaps.isChecked()
        fill_holes=ui.chkFillHoles.isChecked()
        snap_fill=ui.chkSnapForFill.isChecked()
        log_full=ui.chkLogFullCover.isChecked()
        ctol=ui.clusterTolSpin.value()
        drop_cluster=ui.chkDropCluster.isChecked()

        crs=layer.crs(); wkb=layer.wkbType(); crs_wkt=crs.toWkt()

        if to_gpkg:
            if not gpkg:
                QMessageBox.warning(self.iface.mainWindow(),"Topo Inspector","Chưa chọn GeoPackage.")
                return
            nm=layer.name()
            nm_clean=f"{nm}_cleaned"; nm_gaps=f"{nm}_gaps"; nm_full=f"{nm}_fully_covered"
            flds=QgsFields(); [flds.append(f) for f in layer.fields()]; flds.append(QgsField("src_fid",QVariant.LongLong))
            gaps_f=QgsFields(); gaps_f.append(QgsField("gap_id",QVariant.LongLong)); gaps_f.append(QgsField("gap_area",QVariant.Double))
            full_f=QgsFields(); full_f.append(QgsField("src_fid",QVariant.LongLong))
            opt=QgsVectorFileWriter.SaveVectorOptions(); opt.driverName="GPKG"; opt.layerName=nm_clean; opt.actionOnExistingFile=QgsVectorFileWriter.CreateOrOverwriteLayer
            w_clean=QgsVectorFileWriter.create(gpkg, flds, wkb, crs, QgsCoordinateTransformContext(), opt)
            w_gaps=w_full=None
            if make_gaps or fill_holes:
                gopt=QgsVectorFileWriter.SaveVectorOptions(); gopt.driverName="GPKG"; gopt.layerName=nm_gaps; gopt.actionOnExistingFile=QgsVectorFileWriter.CreateOrOverwriteLayer
                w_gaps=QgsVectorFileWriter.create(gpkg, gaps_f, QgsWkbTypes.Polygon, crs, QgsCoordinateTransformContext(), gopt)
            if log_full:
                fopt=QgsVectorFileWriter.SaveVectorOptions(); fopt.driverName="GPKG"; fopt.layerName=nm_full; fopt.actionOnExistingFile=QgsVectorFileWriter.CreateOrOverwriteLayer
                w_full=QgsVectorFileWriter.create(gpkg, full_f, wkb, crs, QgsCoordinateTransformContext(), fopt)
        else:
            out=QgsVectorLayer(f"{QgsWkbTypes.displayString(wkb)}?crs={crs_wkt}", f"{layer.name()}_cleaned", "memory")
            pr=out.dataProvider()
            flds=QgsFields(); [flds.append(f) for f in layer.fields()]; flds.append(QgsField("src_fid",QVariant.LongLong))
            pr.addAttributes(flds); out.updateFields()
            gaps=full=None; gr=fr=None; gaps_f=full_f=None
            if make_gaps or fill_holes:
                gaps=QgsVectorLayer(f"Polygon?crs={crs_wkt}", f"{layer.name()}_gaps", "memory"); gr=gaps.dataProvider()
                gaps_f=QgsFields(); gaps_f.append(QgsField("gap_id",QVariant.LongLong)); gaps_f.append(QgsField("gap_area",QVariant.Double))
                gr.addAttributes(gaps_f); gaps.updateFields()
            if log_full:
                full=QgsVectorLayer(f"{QgsWkbTypes.displayString(wkb)}?crs={crs_wkt}", f"{layer.name()}_fully_covered", "memory"); fr=full.dataProvider()
                full_f=QgsFields(); full_f.append(QgsField("src_fid",QVariant.LongLong))
                fr.addAttributes(full_f); full.updateFields()

        req=QgsFeatureRequest()
        if use_extent:
            try:
                req.setFilterRect(iface.mapCanvas().extent())
            except Exception:
                pass
        sel=set(layer.selectedFeatureIds()) if selected_only else set()
        feats=[f for f in layer.getFeatures(req) if (not sel or f.id() in sel)]
        feats = feats[::-1] if same_top_one else feats

        prog=QProgressDialog("Đang xử lý Polygon…","Dừng",0,len(feats),self.iface.mainWindow())
        prog.setWindowModality(Qt.WindowModal); prog.setMinimumDuration(0)
        upper_idx=QgsSpatialIndex(); upper_store={}; uid=1; gout=[]

        for i,ft in enumerate(feats):
            if prog.wasCanceled():
                break
            prog.setValue(i)

            g=ft.geometry()
            if do_invalid:
                g=_safe_valid(g)
            else:
                if not g or g.isEmpty():
                    g=None
            if not g:
                continue

            if ctol>0:
                try:
                    gb=g.buffer(-ctol,1)
                    too_small = (not gb) or gb.isEmpty()
                    if too_small and drop_cluster:
                        if log_full:
                            attrs=[int(ft.id())]
                            if to_gpkg:
                                nf=QgsFeature(); nf.setFields(full_f); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); w_full.addFeature(nf)
                            else:
                                nf=QgsFeature(full.fields()); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); fr.addFeatures([nf])
                        continue
                except Exception:
                    pass

            g_out=g
            if use_overlap and upper_store:
                cand_ids=upper_idx.intersects(g.boundingBox())
                cand=[upper_store[k] for k in cand_ids if k in upper_store]
                if cand:
                    if mode_ultra:
                        for cg in cand:
                            try:
                                g_out=g_out.difference(cg)
                            except Exception:
                                pass
                    else:
                        try:
                            u=QgsGeometry.unaryUnion(cand)
                        except Exception:
                            u=cand[0]
                            for c in cand[1:]:
                                try:
                                    u=u.combine(c)
                                except Exception:
                                    try:
                                        u=u.union(c)
                                    except Exception:
                                        pass
                        try:
                            g_out=g.difference(u)
                        except Exception:
                            pass

            if (not g_out) or g_out.isEmpty():
                if log_full:
                    attrs=[int(ft.id())]
                    if to_gpkg:
                        nf=QgsFeature(); nf.setFields(full_f); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); w_full.addFeature(nf)
                    else:
                        nf=QgsFeature(full.fields()); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); fr.addFeatures([nf])
                continue

            if drop_sliver and area_thr>0:
                try:
                    if g_out.area()<area_thr:
                        if log_full:
                            attrs=[int(ft.id())]
                            if to_gpkg:
                                nf=QgsFeature(); nf.setFields(full_f); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); w_full.addFeature(nf)
                            else:
                                nf=QgsFeature(full.fields()); nf.setAttributes(attrs); nf.setGeometry(_to_target(g,wkb)); fr.addFeatures([nf])
                        continue
                except Exception:
                    pass

            attrs=[ft[a.name()] for a in layer.fields()] + [int(ft.id())]
            if to_gpkg:
                nf=QgsFeature(); nf.setFields(flds); nf.setAttributes(attrs); nf.setGeometry(_to_target(g_out,wkb)); w_clean.addFeature(nf)
            else:
                nf=QgsFeature(out.fields()); nf.setAttributes(attrs); nf.setGeometry(_to_target(g_out,wkb)); pr.addFeatures([nf])
            gout.append(g_out)

            try:
                f_fake=QgsFeature(uid); f_fake.setGeometry(g); upper_idx.insertFeature(f_fake); upper_store[uid]=g; uid+=1
            except Exception:
                pass

        prog.setValue(len(feats))

        if (make_gaps or fill_holes) and gout:
            U=None
            try:
                U=QgsGeometry.unaryUnion(gout)
            except Exception:
                for gg in gout:
                    if U is None:
                        U=gg
                    else:
                        try:
                            U=U.combine(gg)
                        except Exception:
                            try:
                                U=U.union(gg)
                            except Exception:
                                pass
            if U and not U.isEmpty():
                if snap_fill and ctol>0:
                    try:
                        U=U.buffer(ctol/2.0,1).buffer(-ctol/2.0,1)
                    except Exception:
                        pass
                mp=U.asMultiPolygon()
                polys=mp if mp else ([U.asPolygon()] if U.asPolygon() else [])
                gid=1
                for poly in polys:
                    if len(poly)>1:
                        for ring in poly[1:]:
                            hole=QgsGeometry.fromPolygonXY([ring])
                            if (not hole) or hole.isEmpty():
                                continue
                            if (area_thr>0) and (hole.area()<area_thr):
                                continue
                            if make_gaps:
                                if to_gpkg:
                                    gf=QgsFeature(); gf.setFields(gaps_f); gf.setAttributes([gid, float(hole.area())]); gf.setGeometry(hole); w_gaps.addFeature(gf)
                                else:
                                    gf=QgsFeature(gaps.fields()); gf.setAttributes([gid, float(hole.area())]); gf.setGeometry(hole); gr.addFeatures([gf])
                            if fill_holes:
                                attrs=[None]*len(layer.fields()) + [-1]
                                gfill=_to_target(hole,wkb)
                                if to_gpkg:
                                    nf=QgsFeature(); nf.setFields(flds); nf.setAttributes(attrs); nf.setGeometry(gfill); w_clean.addFeature(nf)
                                else:
                                    nf=QgsFeature(out.fields()); nf.setAttributes(attrs); nf.setGeometry(gfill); pr.addFeatures([nf])
                            gid+=1

        if to_gpkg:
            del w_clean
            if (make_gaps or fill_holes) and 'w_gaps' in locals() and w_gaps:
                del w_gaps
            if log_full and 'w_full' in locals() and w_full:
                del w_full
        else:
            out.updateExtents(); QgsProject.instance().addMapLayer(out)
            if make_gaps and 'gaps' in locals() and gaps:
                gaps.updateExtents(); QgsProject.instance().addMapLayer(gaps)
            if log_full and 'full' in locals() and full:
                full.updateExtents(); QgsProject.instance().addMapLayer(full)

        QMessageBox.information(self.iface.mainWindow(),"Topo Inspector","Xong Polygon.")

    # ------------- Lines (như 0.8.8a) -------------
    def _run_lines(self, layer):
        ui=self.ui
        use_extent=ui.chkUseExtent.isChecked()
        selected_only=ui.chkSelectedOnly.isChecked()
        to_gpkg=ui.chkToGpkg.isChecked()
        gpkg=ui.txtGpkg.text().strip()
        ctol=ui.clusterTolSpin.value()
        rmdup=ui.chkRemoveLineDup.isChecked()

        crs=layer.crs(); wkb=layer.wkbType(); crs_wkt=crs.toWkt()

        if to_gpkg:
            if not gpkg:
                QMessageBox.warning(self.iface.mainWindow(),"Topo Inspector","Chưa chọn GeoPackage.")
                return
            nm=f"{layer.name()}_cleaned"
            flds=QgsFields(); [flds.append(f) for f in layer.fields()]; flds.append(QgsField("src_fid",QVariant.LongLong))
            opt=QgsVectorFileWriter.SaveVectorOptions(); opt.driverName="GPKG"; opt.layerName=nm; opt.actionOnExistingFile=QgsVectorFileWriter.CreateOrOverwriteLayer
            w=QgsVectorFileWriter.create(gpkg, flds, wkb, crs, QgsCoordinateTransformContext(), opt)
        else:
            out=QgsVectorLayer(f"{QgsWkbTypes.displayString(wkb)}?crs={crs_wkt}", f"{layer.name()}_cleaned", "memory")
            pr=out.dataProvider(); flds=QgsFields(); [flds.append(f) for f in layer.fields()]; flds.append(QgsField("src_fid",QVariant.LongLong)); pr.addAttributes(flds); out.updateFields()

        req=QgsFeatureRequest()
        if use_extent:
            try:
                req.setFilterRect(iface.mapCanvas().extent())
            except Exception:
                pass
        sel=set(layer.selectedFeatureIds()) if selected_only else set()
        feats=[f for f in layer.getFeatures(req) if (not sel or f.id() in sel)]

        kept=[]
        prog=QProgressDialog("Đang xử lý Line…","Dừng",0,len(feats),self.iface.mainWindow())
        prog.setWindowModality(Qt.WindowModal); prog.setMinimumDuration(0)

        for i,ft in enumerate(feats):
            if prog.wasCanceled():
                break
            prog.setValue(i)

            g=_safe_valid(ft.geometry())
            if not g:
                continue

            write=True
            if rmdup and ctol>0:
                for kg in kept:
                    try:
                        sym=g.symmetricDifference(kg)
                        if sym and sym.length()<ctol:
                            write=False
                            break
                    except Exception:
                        pass
            if write:
                attrs=[ft[a.name()] for a in layer.fields()] + [int(ft.id())]
                if to_gpkg:
                    nf=QgsFeature(); nf.setFields(flds); nf.setAttributes(attrs); nf.setGeometry(g); w.addFeature(nf)
                else:
                    nf=QgsFeature(out.fields()); nf.setAttributes(attrs); nf.setGeometry(g); pr.addFeatures([nf])
                kept.append(g)

        prog.setValue(len(feats))
        if to_gpkg:
            del w
        else:
            out.updateExtents(); QgsProject.instance().addMapLayer(out)

class _UI(QWidget):
    def __init__(self, plugin):
        super().__init__()
        self.p=plugin
        self._build()

    def _build(self):
        v=QVBoxLayout(self)
        r=QHBoxLayout(); r.addWidget(QLabel("Layer CẦN XỬ LÝ:"))
        self.cbo=QComboBox(); r.addWidget(self.cbo,1)
        b=QPushButton("↻"); b.clicked.connect(self.refresh_layers); r.addWidget(b); v.addLayout(r)

        r=QHBoxLayout(); self.chkUseExtent=QCheckBox("Chỉ trong extent hiện tại"); self.chkUseExtent.setChecked(True); r.addWidget(self.chkUseExtent)
        self.chkSelectedOnly=QCheckBox("Chỉ xử lý các đối tượng đang được chọn"); r.addWidget(self.chkSelectedOnly); v.addLayout(r)

        r=QHBoxLayout(); r.addWidget(QLabel("Same-layer (Polygon) 1..n — 1 TRÊN:"))
        self.radSameTopSmall=QRadioButton("1..n (1 TRÊN)"); self.radSameTopSmall.setChecked(True)
        self.radSameTopBig=QRadioButton("n..1 (n TRÊN)")
        r.addWidget(self.radSameTopSmall); r.addWidget(self.radSameTopBig); v.addLayout(r)

        self.chkUltra=QCheckBox("ULTRA speed (không union cục bộ)"); v.addWidget(self.chkUltra)
        self.chkInvalid=QCheckBox("Fix invalid/self-intersection (vào bản sao)"); self.chkInvalid.setChecked(True); v.addWidget(self.chkInvalid)
        self.chkOverlap=QCheckBox("Erase phần bị che (Overlap/Contains) [Polygon]"); self.chkOverlap.setChecked(True); v.addWidget(self.chkOverlap)
        self.chkSliver=QCheckBox("Loại sliver polygons (< area)"); self.chkSliver.setChecked(True); v.addWidget(self.chkSliver)

        r=QHBoxLayout(); r.addWidget(QLabel("Sliver/GAP area tối thiểu ="))
        self.areaSpin=QDoubleSpinBox(); self.areaSpin.setDecimals(6); self.areaSpin.setRange(0.0,1e12); self.areaSpin.setValue(1.0); r.addWidget(self.areaSpin)
        r.addWidget(QLabel("Cluster tolerance (map units) =")); self.clusterTolSpin=QDoubleSpinBox(); self.clusterTolSpin.setDecimals(6); self.clusterTolSpin.setRange(0.0,1e6); self.clusterTolSpin.setValue(0.5); r.addWidget(self.clusterTolSpin); v.addLayout(r)

        self.chkDropCluster=QCheckBox("Loại đối tượng nhỏ hơn cluster tolerance [Polygon]"); self.chkDropCluster.setChecked(False); v.addWidget(self.chkDropCluster)

        r=QHBoxLayout(); self.chkToGpkg=QCheckBox("Ghi trực tiếp GeoPackage (.gpkg)"); r.addWidget(self.chkToGpkg)
        self.txtGpkg=QLineEdit(); self.txtGpkg.setPlaceholderText("Đường dẫn file .gpkg đầu ra"); r.addWidget(self.txtGpkg,1)
        def _browse():
            p,_=QFileDialog.getSaveFileName(self,"Chọn GeoPackage đầu ra","","GeoPackage (*.gpkg)")
            if p: self.txtGpkg.setText(p if p.lower().endswith(".gpkg") else p+".gpkg")
        b=QPushButton("..."); b.clicked.connect(_browse); r.addWidget(b); v.addLayout(r)

        self.chkMakeGaps=QCheckBox("Tạo layer GAPS (vùng TRỐNG)"); v.addWidget(self.chkMakeGaps)
        self.chkFillHoles=QCheckBox("Fill holes (auto) — lấp vùng TRỐNG vào lớp kết quả"); v.addWidget(self.chkFillHoles)
        self.chkSnapForFill=QCheckBox("Snap khi Fill (dùng cluster tol)"); v.addWidget(self.chkSnapForFill)
        self.chkLogFullCover=QCheckBox("Log FULLY COVERED (đối tượng bị che 100%)"); self.chkLogFullCover.setChecked(True); v.addWidget(self.chkLogFullCover)
        self.chkRemoveLineDup=QCheckBox("Loại line bị trùng trong cluster tol"); v.addWidget(self.chkRemoveLineDup)

        r=QHBoxLayout(); self.btnScan=QPushButton("Scan (liệt kê lỗi)"); self.btnScan.clicked.connect(self.p.scan); r.addWidget(self.btnScan)
        self.btnClear=QPushButton("Xóa danh sách"); self.btnClear.clicked.connect(lambda:self.lst.clear()); r.addWidget(self.btnClear); v.addLayout(r)
        self.lst=QListWidget(); v.addWidget(self.lst,1)

        self.btnRun=QPushButton("Tạo bản SAO CHÉP đã xử lý (non-destructive)"); self.btnRun.clicked.connect(self.p.build_output); v.addWidget(self.btnRun)
        self.status=QLabel("Ready."); v.addWidget(self.status)

    def refresh_layers(self):
        self.cbo.clear()
        for lyr in QgsProject.instance().mapLayers().values():
            if hasattr(lyr,"geometryType"):
                self.cbo.addItem(lyr.name(), lyr.id())

    def cur_layer(self):
        data=self.cbo.currentData()
        if not data:
            for lyr in QgsProject.instance().mapLayers().values():
                if hasattr(lyr,"geometryType"):
                    self.cbo.setCurrentText(lyr.name())
                    return lyr
            return None
        for lyr in QgsProject.instance().mapLayers().values():
            if lyr.id()==data:
                return lyr
        return None
''', encoding="utf-8")

updateAvailablePlugins()
try:
    loadPlugin('TopoInspector'); startPlugin('TopoInspector')
    iface.messageBar().pushSuccess("Topo Inspector", "Đã cài & bật v0.8.8b (fix SpatialIndex).")
except Exception as e:
    print("load/start plugin:", e)
