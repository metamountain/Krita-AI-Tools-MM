/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "KisToolRemoveBg.h"
#include "AiServerConfig.h"

#include <klocalizedstring.h>
#include <kundo2magicstring.h>
#include <kundo2command.h>

#include <KoColorSpace.h>
#include <KoPointerEvent.h>
#include <KoViewConverter.h>

#include <KisOptimizedBrushOutline.h>
#include <KisOptionCollectionWidget.h>
#include <KisViewManager.h>
#include <KisMainWindow.h>
#include <kis_canvas2.h>
#include <kis_command_utils.h>
#include <kis_cursor.h>
#include <kis_default_bounds.h>
#include <kis_image.h>
#include <kis_node.h>
#include <kis_node_commands_adapter.h>
#include <kis_paint_device.h>
#include <kis_pixel_selection.h>
#include <kis_processing_applicator.h>
#include <kis_sequential_iterator.h>
#include <kis_selection_filters.h>
#include <kis_selection_options.h>
#include <kis_selection_tool_helper.h>
#include <kis_transaction.h>
#include <kis_transparency_mask.h>

#include <QAction>
#include <QActionGroup>
#include <QBuffer>
#include <QCheckBox>
#include <QComboBox>
#include <QDockWidget>
#include <QFile>
#include <QHBoxLayout>
#include <QIcon>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QLineF>
#include <QMenu>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QProgressBar>
#include <QTimer>
#include <QToolButton>
#include <QUrl>
#include <QVariant>
#include <QVBoxLayout>
#include <QWidget>

namespace {

// View-pixel distance before a click becomes a box drag.
constexpr qreal kBoxDragThreshold = 6.0;

} // namespace

// ---------------------------------------------------------------------------
// Construction / activation
// ---------------------------------------------------------------------------

KisToolRemoveBg::KisToolRemoveBg(KoCanvasBase *canvas)
    : KisToolSelect(canvas,
                    KisCursor::load("tool_rectangular_selection_cursor.png", 6, 6),
                    i18n("Remove Background"))
    , m_nam(new QNetworkAccessManager(this))
{
    setObjectName(QStringLiteral("tool_removebg"));
    loadDefaultModels();
    // Attach the toolbox context menu as soon as the event loop runs, so the
    // right-click quick settings work even before the first left-click on the
    // canvas. Guarded and idempotent; activate() retries it as well.
    QTimer::singleShot(0, this, [this]() {
        setupToolBoxContextMenu(false);
    });
}

KisToolRemoveBg::~KisToolRemoveBg()
{
    releaseToolBoxMenu();
}

void KisToolRemoveBg::activate(const QSet<KoShape *> &shapes)
{
    KisToolSelect::activate(shapes);
    // Claim/refresh the toolbox context menu on every activation: the active
    // document view always owns the menu of its own toolbox button.
    setupToolBoxContextMenu(true);
    // Lazily fetch the model list once, while ComfyUI may be reachable. The
    // reply doubles as the connection health check for the green/red lamp.
    fetchModels();
}

void KisToolRemoveBg::deactivate()
{
    cancelActiveRequest();
    m_dragging = false;
    m_dragExceededThreshold = false;
    m_rubberViewRect = QRectF();
    endSelectInteraction();
    setBusy(false);
    updateCanvas();
    KisToolSelect::deactivate();
}

// ---------------------------------------------------------------------------
// Painting -- only the live drag rectangle is ever drawn; there are no
// persistent markers or boxes on the canvas. The outline is erased the moment
// the drag ends (see endPrimaryAction).
// ---------------------------------------------------------------------------

void KisToolRemoveBg::paint(QPainter &gc, const KoViewConverter &converter)
{
    Q_UNUSED(converter); // pixelToView() applies the converter internally
    if (!m_dragging || !m_dragExceededThreshold) {
        return;
    }
    KisOptimizedBrushOutline path;
    path.addRect(pixelToView(m_dragRect).toAlignedRect());
    paintToolOutline(&gc, path);
}

// ---------------------------------------------------------------------------
// Pointer input -- one combined click-or-drag gesture. Short click (< 6 view px
// movement) removes the background of the whole canvas/layer; hold-and-drag
// (>= 6 view px) restricts the run to the dragged box. Shift/Alt combinations
// are handled natively by KisToolSelectBase and resolved via selectionAction()
// at release time (snapshotted before endSelectInteraction()).
// ---------------------------------------------------------------------------

void KisToolRemoveBg::beginPrimaryAction(KoPointerEvent *event)
{
    KisToolSelect::beginPrimaryAction(event);
    if (isMovingSelection() || !selectionEditable()) {
        return;
    }
    beginSelectInteraction();
    m_dragging = true;
    m_dragExceededThreshold = false;
    m_dragStart = convertToPixelCoord(event);
    m_dragRect = QRectF(m_dragStart, QSizeF(0, 0));
    m_rubberViewRect = QRectF();
}

void KisToolRemoveBg::continuePrimaryAction(KoPointerEvent *event)
{
    if (isMovingSelection()) {
        KisToolSelect::continuePrimaryAction(event);
        return;
    }
    if (!m_dragging) {
        return;
    }
    const QPointF pixelPoint = convertToPixelCoord(event);
    m_dragRect = QRectF(m_dragStart, pixelPoint).normalized();
    const QPointF viewStart = pixelToView(m_dragStart);
    const QPointF viewPoint = pixelToView(pixelPoint);
    if (!m_dragExceededThreshold) {
        if (QLineF(viewStart, viewPoint).length() < kBoxDragThreshold) {
            return;
        }
        m_dragExceededThreshold = true;
    }
    const QRectF newViewRect = pixelToView(m_dragRect).adjusted(-4, -4, 4, 4);
    updateCanvasViewRect(m_rubberViewRect.united(newViewRect));
    m_rubberViewRect = newViewRect;
}

void KisToolRemoveBg::endPrimaryAction(KoPointerEvent *event)
{
    if (isMovingSelection()) {
        KisToolSelect::endPrimaryAction(event);
        return;
    }
    if (!m_dragging) {
        endSelectInteraction();
        return;
    }

    // Snapshot the selection action BEFORE ending the interaction: by the time
    // the HTTP reply returns, the user has usually released Shift/Alt.
    const SelectionAction action = selectionAction();
    const bool wasBox = m_dragExceededThreshold;
    const QPointF pixelPoint = convertToPixelCoord(event);

    m_dragging = false;
    m_dragExceededThreshold = false;
    if (!m_rubberViewRect.isEmpty()) {
        updateCanvasViewRect(m_rubberViewRect); // erase the rubber band at once
        m_rubberViewRect = QRectF();
    }
    endSelectInteraction();

    if (wasBox) {
        submitRequest(true, QRectF(m_dragStart, pixelPoint).normalized(), action);
    } else {
        submitRequest(false, QRectF(), action);
    }
}

void KisToolRemoveBg::submitRequest(bool box, const QRectF &boxRect, SelectionAction action)
{
    m_pendingBox = box;
    m_pendingBoxRect = box ? boxRect.toAlignedRect() : QRect();
    m_pendingAction = (action == SELECTION_DEFAULT) ? SELECTION_REPLACE : action;

    if (m_activeReply) {
        // A run is already in flight; ignore the new request (one run at a
        // time keeps the UI and the GPU state simple and predictable).
        return;
    }
    sendRun(box ? &m_pendingBoxRect : nullptr);
}

void KisToolRemoveBg::runFullImage()
{
    if (m_activeReply) {
        return; // already busy
    }
    SelectionAction action = selectionAction();
    m_pendingAction = (action == SELECTION_DEFAULT) ? SELECTION_REPLACE : action;
    m_pendingBox = false;
    m_pendingBoxRect = QRect();
    sendRun(nullptr);
}

// ---------------------------------------------------------------------------
// Cursors
// ---------------------------------------------------------------------------

void KisToolRemoveBg::resetCursorStyle()
{
    if (m_busy) {
        useCursor(KisCursor::waitCursor());
        return;
    }
    switch (selectionAction()) {
    case SELECTION_ADD:
        useCursor(KisCursor::load("tool_rectangular_selection_cursor_add.png", 6, 6));
        break;
    case SELECTION_SUBTRACT:
        useCursor(KisCursor::load("tool_rectangular_selection_cursor_sub.png", 6, 6));
        break;
    case SELECTION_INTERSECT:
        useCursor(KisCursor::load("tool_rectangular_selection_cursor_inter.png", 6, 6));
        break;
    case SELECTION_SYMMETRICDIFFERENCE:
        useCursor(KisCursor::load("tool_rectangular_selection_cursor_symdiff.png", 6, 6));
        break;
    default:
        KisToolSelect::resetCursorStyle();
        break;
    }
}

// ---------------------------------------------------------------------------
// Networking
// ---------------------------------------------------------------------------

QRect KisToolRemoveBg::currentImageBounds()
{
    const KisImageSP image = currentImage();
    return image ? image->bounds() : QRect();
}

QImage KisToolRemoveBg::captureSourceImage(QRect &boundsOut)
{
    boundsOut = QRect();
    const KisImageSP image = currentImage();
    if (!image) {
        return QImage();
    }
    boundsOut = image->bounds();
    if (boundsOut.isEmpty()) {
        return QImage();
    }

    KisPaintDeviceSP device;
    if (sampleLayersMode() == SampleCurrentLayer) {
        const KisNodeSP node = currentNode();
        if (node) {
            device = node->projection();
            if (!device) {
                device = node->paintDevice();
            }
            if (device && device->exactBounds().isEmpty()) {
                device = nullptr; // fall back to merged projection on empty layer
            }
        }
    }
    if (!device) {
        device = image->projection();
    }
    if (!device) {
        return QImage();
    }
    return device->convertToQImage(nullptr,
                                   boundsOut.x(), boundsOut.y(),
                                   boundsOut.width(), boundsOut.height());
}

void KisToolRemoveBg::cancelActiveRequest()
{
    // The in-flight reply (if any) keeps running, but its handler sees the
    // mismatched m_activeReply pointer, ignores the result and deletes the
    // reply via deleteLater(). No stale response can ever reach the UI.
    m_activeReply = nullptr;
    m_activeRequest = RequestKind::None;
}

void KisToolRemoveBg::fetchModels()
{
    if (m_modelsAttempted || m_modelsReply) {
        return; // already tried (once) or a fetch is in flight
    }
    m_modelsAttempted = true;
    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl()
                                 + QStringLiteral("/rmbg/models")));
    m_modelsReply = m_nam->get(request);
    connect(m_modelsReply, &QNetworkReply::finished,
            this, &KisToolRemoveBg::handleModelsReply);
}

void KisToolRemoveBg::sendRun(const QRect *boxRect)
{
    const KisImageSP image = currentImage();
    if (!image) {
        setStatusText(i18n("No open document"));
        return;
    }
    QRect bounds;
    const QImage source = captureSourceImage(bounds);
    if (source.isNull() || bounds.isEmpty()) {
        setStatusText(i18n("No canvas image to analyze"));
        return;
    }

    QBuffer buffer;
    if (!buffer.open(QIODevice::WriteOnly) || !source.save(&buffer, "PNG")) {
        setStatusText(i18n("Failed to encode the canvas image"));
        return;
    }

    // Build the URL: model id plus an optional crop box in source-local
    // coordinates (the server runs the model on the crop and returns a
    // full-size matte with the result placed back at the box position).
    QString url = AiServerConfig::serverBaseUrl() + QStringLiteral("/rmbg/run?model=")
                  + QString::fromUtf8(QUrl::toPercentEncoding(m_selectedModel));
    if (boxRect && !boxRect->isEmpty()) {
        // QRect::right()/bottom() are inclusive (x + width - 1); the server
        // expects the exclusive end, so compute it from x/y + width/height.
        const int x0 = qBound(0, boxRect->x() - bounds.x(), bounds.width());
        const int y0 = qBound(0, boxRect->y() - bounds.y(), bounds.height());
        const int x1 = qBound(0, boxRect->x() + boxRect->width() - bounds.x(), bounds.width());
        const int y1 = qBound(0, boxRect->y() + boxRect->height() - bounds.y(), bounds.height());
        const int w = x1 - x0;
        const int h = y1 - y0;
        if (w > 0 && h > 0) {
            url += QStringLiteral("&x=%1&y=%2&w=%3&h=%4")
                       .arg(x0).arg(y0).arg(w).arg(h);
        }
    }

    m_pendingSourceBounds = bounds;

    QNetworkRequest request{QUrl(url)};
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("image/png"));

    m_activeRequest = RequestKind::Run;
    m_activeReply = m_nam->post(request, buffer.data());
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolRemoveBg::handleRunReply);
    setBusy(true);
    setStatusText(i18n("Removing background..."));
    showToast(i18n("Remove BG: running %1...").arg(currentModelLabel()), 2000);
}

void KisToolRemoveBg::freeVram()
{
    if (m_activeReply) {
        return; // busy; do not interleave requests
    }
    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl()
                                 + QStringLiteral("/rmbg/unload")));
    m_activeRequest = RequestKind::Unload;
    m_activeReply = m_nam->post(request, QByteArray());
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolRemoveBg::handleUnloadReply);
    setBusy(true);
    setStatusText(i18n("Freeing VRAM..."));
}

void KisToolRemoveBg::handleModelsReply()
{
    QNetworkReply *reply = qobject_cast<QNetworkReply *>(sender());
    if (!reply || reply != m_modelsReply) {
        if (reply) {
            reply->deleteLater();
        }
        return;
    }
    m_modelsReply = nullptr;

    if (reply->error() != QNetworkReply::NoError) {
        // ComfyUI unreachable: keep the hardcoded defaults.
        setConnState(ConnState::Disconnected);
        reply->deleteLater();
        rebuildModelCombo();
        return;
    }
    setConnState(ConnState::Connected);
    const QByteArray payload = reply->readAll();
    reply->deleteLater();

    const QJsonObject object = QJsonDocument::fromJson(payload).object();
    const QJsonArray array = object.value(QStringLiteral("models")).toArray();
    QVector<ModelEntry> models;
    int availableCount = 0;
    for (const QJsonValue &value : array) {
        const QJsonObject entryObject = value.toObject();
        ModelEntry entry;
        entry.id = entryObject.value(QStringLiteral("id")).toString();
        entry.label = entryObject.value(QStringLiteral("label")).toString();
        entry.available = entryObject.value(QStringLiteral("available")).toBool(true);
        if (!entry.id.isEmpty()) {
            if (entry.available) {
                ++availableCount;
            }
            models.append(entry);
        }
    }

    // Only replace the defaults when the server actually offers a usable model.
    if (availableCount > 0) {
        m_models = models;
        bool keep = false;
        for (const ModelEntry &entry : m_models) {
            if (entry.id == m_selectedModel) {
                keep = true;
                break;
            }
        }
        if (!keep) {
            const QString fallback = object.value(QStringLiteral("default")).toString();
            if (!fallback.isEmpty()) {
                m_selectedModel = fallback;
            } else {
                m_selectedModel = m_models.first().id;
            }
        }
    }
    m_modelsFetched = true;
    rebuildModelCombo();
}

void KisToolRemoveBg::handleRunReply()
{
    QNetworkReply *reply = qobject_cast<QNetworkReply *>(sender());
    if (!reply) {
        return;
    }
    if (reply != m_activeReply) {
        reply->deleteLater();
        return;
    }
    m_activeReply = nullptr;
    m_activeRequest = RequestKind::None;

    const int httpStatus =
        reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
    const QNetworkReply::NetworkError networkError = reply->error();
    const QString errorText = reply->errorString();
    const QByteArray payload = reply->readAll();
    const QByteArray msHeader = reply->rawHeader("X-Rmbg-Ms");
    reply->deleteLater();

    if (networkError != QNetworkReply::NoError) {
        setConnState(ConnState::Disconnected);
        setBusy(false);
        const QString msg = (httpStatus == 404)
                                ? i18n("Remove BG: restart ComfyUI (route 404)")
                                : i18n("Remove BG: ComfyUI error (%1)").arg(errorText);
        setStatusText(msg);
        showToast(msg, 4500);
        return;
    }
    setConnState(ConnState::Connected);

    QImage matte = QImage::fromData(payload, "PNG");
    if (matte.isNull()) {
        setBusy(false);
        setStatusText(i18n("Remove BG: invalid matte response"));
        showToast(i18n("Remove BG: invalid response"), 3500);
        return;
    }

    setBusy(false);
    const QRect matteBounds = m_pendingSourceBounds;

    bool erased = false;
    if (m_outputMode == OutputMode::Erase) {
        if (canEraseCurrentNode()) {
            applyErase(matte, matteBounds);
            erased = true;
        } else {
            showToast(i18n("Remove BG: layer not erasable, added a transparency mask instead"), 3500);
        }
    }

    if (!erased) {
        KisPixelSelectionSP selection = buildSelectionFromMatte(matte, matteBounds);
        if (!selection) {
            setStatusText(i18n("Remove BG: could not build the selection"));
            return;
        }
        if (m_outputMode == OutputMode::Selection) {
            applySelection(selection, m_pendingAction);
        } else {
            applyTransparencyMask(selection, currentModelLabel());
        }
    }
    if (!msHeader.isEmpty()) {
        setStatusText(i18n("Remove BG · %1 ms").arg(QString::fromUtf8(msHeader)));
    }
    updateCanvas();
}

void KisToolRemoveBg::handleUnloadReply()
{
    QNetworkReply *reply = qobject_cast<QNetworkReply *>(sender());
    if (!reply) {
        return;
    }
    if (reply != m_activeReply) {
        reply->deleteLater();
        return;
    }
    m_activeReply = nullptr;
    m_activeRequest = RequestKind::None;
    setBusy(false);
    const bool ok = reply->error() == QNetworkReply::NoError;
    const QString errorText = reply->errorString();
    reply->deleteLater();
    setConnState(ok ? ConnState::Connected : ConnState::Disconnected);
    if (ok) {
        setStatusText(i18n("VRAM freed"));
        showToast(i18n("Remove BG: VRAM freed"), 2000);
    } else {
        setStatusText(i18n("Free VRAM failed: %1").arg(errorText));
    }
}

// ---------------------------------------------------------------------------
// Model registry helpers
// ---------------------------------------------------------------------------

void KisToolRemoveBg::loadDefaultModels()
{
    m_models.clear();
    m_models.append(ModelEntry{QStringLiteral("birefnet_hr"),
                               i18n("BiRefNet HR (2K)"), true});
    m_models.append(ModelEntry{QStringLiteral("birefnet_matting"),
                               i18n("BiRefNet Matting (Hair/Alpha)"), true});
    m_models.append(ModelEntry{QStringLiteral("birefnet_dynamic"),
                               i18n("BiRefNet Dynamic"), true});
    m_models.append(ModelEntry{QStringLiteral("birefnet_general"),
                               i18n("BiRefNet General"), true});
    m_models.append(ModelEntry{QStringLiteral("rmbg_2"),
                               i18n("RMBG 2.0"), true});
}

void KisToolRemoveBg::rebuildModelCombo()
{
    if (!m_modelCombo) {
        return;
    }
    if (m_models.isEmpty()) {
        loadDefaultModels();
    }
    const QString keepId = m_selectedModel;
    m_modelCombo->blockSignals(true);
    m_modelCombo->clear();
    int selectedIndex = -1;
    for (const ModelEntry &entry : m_models) {
        if (!entry.available) {
            continue; // only offer models the server can actually run
        }
        m_modelCombo->addItem(entry.label, entry.id);
        if (entry.id == keepId) {
            selectedIndex = m_modelCombo->count() - 1;
        }
    }
    if (selectedIndex < 0 && m_modelCombo->count() > 0) {
        selectedIndex = 0;
    }
    if (selectedIndex >= 0) {
        m_modelCombo->setCurrentIndex(selectedIndex);
        m_selectedModel = m_modelCombo->itemData(selectedIndex).toString();
    }
    m_modelCombo->blockSignals(false);
}

QString KisToolRemoveBg::currentModelLabel() const
{
    for (const ModelEntry &entry : m_models) {
        if (entry.id == m_selectedModel) {
            return entry.label;
        }
    }
    return m_selectedModel;
}

void KisToolRemoveBg::setModel(const QString &modelId)
{
    m_selectedModel = modelId;
    if (m_modelCombo) {
        for (int i = 0; i < m_modelCombo->count(); ++i) {
            if (m_modelCombo->itemData(i).toString() == modelId) {
                m_modelCombo->setCurrentIndex(i);
                break;
            }
        }
    }
}

void KisToolRemoveBg::setOutputMode(OutputMode mode)
{
    m_outputMode = mode;
    for (int i = 0; i < 3; ++i) {
        if (m_modeButtons[i]) {
            m_modeButtons[i]->setChecked(static_cast<int>(mode) == i);
        }
    }
}

// ---------------------------------------------------------------------------
// Matte application
// ---------------------------------------------------------------------------

KisPixelSelectionSP KisToolRemoveBg::buildSelectionFromMatte(const QImage &matte,
                                                             const QRect &matteBounds)
{
    Q_UNUSED(matteBounds);
    const KisImageSP image = currentImage();
    if (!image) {
        return KisPixelSelectionSP();
    }
    const QRect bounds = image->bounds();
    if (bounds.isEmpty()) {
        return KisPixelSelectionSP();
    }

    QImage mask = matte.convertToFormat(QImage::Format_Grayscale8).copy();
    if (m_invert) {
        for (int y = 0; y < mask.height(); ++y) {
            uchar *line = mask.scanLine(y);
            for (int x = 0; x < mask.width(); ++x) {
                line[x] = static_cast<uchar>(255 - line[x]);
            }
        }
    }
    if (mask.size() != bounds.size()) {
        mask = mask.scaled(bounds.size(), Qt::IgnoreAspectRatio, Qt::FastTransformation);
    }

    KisPixelSelectionSP selection =
        new KisPixelSelection(new KisSelectionDefaultBounds(image->projection()));
    // writeBytes() expects tightly packed rows; constScanLine() may carry Qt
    // padding after the first width() bytes, so copy row by row.
    for (int y = 0; y < mask.height(); ++y) {
        const uchar *row = mask.constScanLine(y);
        selection->writeBytes(row, bounds.x(), bounds.y() + y, mask.width(), 1);
    }

    // Krita's native selection adjustments from KisSelectionOptions.
    const int grow = growSelection();
    const int feather = featherSelection();
    if (grow > 0) {
        KisGrowSelectionFilter filter(grow, grow);
        const QRect rect = selection->selectedRect();
        filter.process(selection, (rect.isValid() ? rect : bounds).adjusted(-grow, -grow, grow, grow));
    } else if (grow < 0) {
        KisShrinkSelectionFilter filter(-grow, -grow, false);
        const QRect rect = selection->selectedRect();
        filter.process(selection, rect.isValid() ? rect : bounds);
    }
    if (feather > 0) {
        KisFeatherSelectionFilter filter(feather);
        const QRect rect = selection->selectedRect();
        filter.process(selection,
                       (rect.isValid() ? rect : bounds).adjusted(-feather, -feather, feather, feather));
    } else if (antiAliasSelection()) {
        KisAntiAliasSelectionFilter filter;
        const QRect rect = selection->selectedRect();
        filter.process(selection, rect.isValid() ? rect : bounds);
    }
    selection->invalidateOutlineCache();
    return selection;
}

void KisToolRemoveBg::applyTransparencyMask(KisPixelSelectionSP selection,
                                            const QString &modelLabel)
{
    const KisImageSP image = currentImage();
    if (!image || !selection) {
        return;
    }
    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas || !kisCanvas->viewManager()) {
        return;
    }

    KisTransparencyMaskSP mask =
        new KisTransparencyMask(image, i18n("Remove BG (%1)").arg(modelLabel));

    // Walk up from the current node to the nearest layer that accepts the mask.
    KisNodeSP node = currentNode();
    KisLayerSP parentLayer;
    while (node) {
        if (node->allowAsChild(mask)) {
            parentLayer = qobject_cast<KisLayer *>(node.data());
            if (parentLayer) {
                break;
            }
        }
        node = node->parent();
    }
    if (!parentLayer) {
        setStatusText(i18n("No layer available for a transparency mask"));
        showToast(i18n("Remove BG: no suitable layer for the mask"), 3500);
        return;
    }

    mask->initSelection(static_cast<KisPaintDeviceSP>(selection), parentLayer);

    KisNodeCommandsAdapter adapter(kisCanvas->viewManager());
    adapter.addNodeAsync(mask, parentLayer, parentLayer->lastChild());
    setStatusText(i18n("Transparency mask added"));
    showToast(i18n("Remove BG: transparency mask added"), 2000);
}

void KisToolRemoveBg::applySelection(KisPixelSelectionSP selection, SelectionAction action)
{
    const KisImageSP image = currentImage();
    if (!image || !selection) {
        return;
    }
    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas) {
        return;
    }
    KisProcessingApplicator applicator(image,
                                       currentNode(),
                                       KisProcessingApplicator::NO_IMAGE_UPDATES,
                                       KisImageSignalVector(),
                                       kundo2_i18n("Remove BG Selection"));
    KisSelectionToolHelper helper(kisCanvas, kundo2_i18n("Remove BG Selection"));
    helper.selectPixelSelection(applicator, selection, action);
    applicator.end();
    setStatusText(i18n("Selection applied"));
}

bool KisToolRemoveBg::canEraseCurrentNode()
{
    const KisNodeSP node = currentNode();
    if (!node) {
        return false;
    }
    if (node->inherits("KisGroupLayer")) {
        return false; // groups have no paint device to erase
    }
    if (!node->isEditable()) {
        return false; // locked / hidden
    }
    const KisPaintDeviceSP device = node->paintDevice();
    return static_cast<bool>(device);
}

void KisToolRemoveBg::applyErase(const QImage &matte, const QRect &matteBounds)
{
    const KisImageSP image = currentImage();
    if (!image) {
        return;
    }
    const KisNodeSP node = currentNode();
    const KisPaintDeviceSP device = node ? node->paintDevice() : KisPaintDeviceSP();
    if (!device) {
        return;
    }
    const KoColorSpace *cs = device->colorSpace();
    if (!cs) {
        return;
    }

    const QImage gray = matte.convertToFormat(QImage::Format_Grayscale8);
    // Only touch the pixels the layer actually has, restricted to the matte
    // region. No full-device fallback: pixels outside the matte must keep their
    // alpha, and multiplying them by 0 would wipe the whole layer.
    QRect applyRect = device->exactBounds().intersected(matteBounds);
    if (applyRect.isEmpty()) {
        setStatusText(i18n("Remove BG: nothing to erase in this region"));
        return;
    }

    // KisProcessingApplicator::NONE (not NO_IMAGE_UPDATES) so Krita repaints
    // the erased layer on screen immediately after the command ran.
    KisProcessingApplicator applicator(image,
                                       node,
                                       KisProcessingApplicator::NONE,
                                       KisImageSignalVector(),
                                       kundo2_i18n("Remove Background"));
    const bool invert = m_invert;
    applicator.applyCommand(new KisCommandUtils::LambdaCommand(
        kundo2_i18n("Remove Background"),
        [device, cs, gray, applyRect, matteBounds, invert]() -> KUndo2Command * {
            KisTransaction tx(kundo2_i18n("Remove Background"), device);
            KisSequentialIterator it(device, applyRect);
            while (it.nextPixel()) {
                const int mx = it.x() - matteBounds.x();
                const int my = it.y() - matteBounds.y();
                uchar alpha = 0;
                if (mx >= 0 && mx < gray.width()
                    && my >= 0 && my < gray.height()) {
                    alpha = gray.constScanLine(my)[mx];
                }
                if (invert) {
                    alpha = static_cast<uchar>(255 - alpha);
                }
                cs->multiplyAlpha(it.rawData(), alpha, 1);
            }
            return tx.endAndTake();
        }));
    applicator.end();
    setStatusText(i18n("Background erased"));
    showToast(i18n("Remove BG: background erased"), 2000);
}

void KisToolRemoveBg::updateCanvas()
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        kisCanvas->updateCanvas();
    }
}

// ---------------------------------------------------------------------------
// Toolbox-icon right-click quick settings menu (multi-view/multi-document safe)
// ---------------------------------------------------------------------------

void KisToolRemoveBg::setupToolBoxContextMenu(bool claimOwnership)
{
    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas || !kisCanvas->viewManager()) {
        return;
    }
    KisMainWindow *mainWindow = kisCanvas->viewManager()->mainWindow();
    if (!mainWindow) {
        return;
    }
    QToolButton *button = mainWindow->findChild<QToolButton *>(toolId());
    if (!button) {
        return;
    }
    m_toolBoxButton = button;

    // Ownership guard: the constructor timer (claimOwnership == false) only
    // claims when the button is unowned or already ours; activate()
    // (claimOwnership == true) always claims for the active document view.
    QObject *owner = button->property("mm_menu_owner").value<QObject *>();
    if (claimOwnership || !owner || owner == this) {
        button->setProperty("mm_menu_owner", QVariant::fromValue<QObject *>(this));
        m_ownsToolBoxMenu = true;
    } else {
        m_ownsToolBoxMenu = false;
    }

    button->setContextMenuPolicy(Qt::CustomContextMenu);
    // Qt::UniqueConnection makes repeated calls idempotent; the connection is
    // dropped automatically when this tool instance is destroyed.
    connect(button, &QToolButton::customContextMenuRequested,
            this, &KisToolRemoveBg::showToolBoxMenu, Qt::UniqueConnection);
}

void KisToolRemoveBg::releaseToolBoxMenu()
{
    QToolButton *button = m_toolBoxButton.data();
    if (!button) {
        return;
    }
    QObject *owner = button->property("mm_menu_owner").value<QObject *>();
    if (owner == this) {
        button->setProperty("mm_menu_owner", QVariant());
    }
    m_toolBoxButton.clear();
    m_ownsToolBoxMenu = false;
}

void KisToolRemoveBg::showToolBoxMenu(const QPoint &pos)
{
    QToolButton *button = m_toolBoxButton.data();
    if (!button) {
        return;
    }
    // Ignore the request if another tool instance currently owns this button.
    QObject *owner = button->property("mm_menu_owner").value<QObject *>();
    if (owner != this) {
        return;
    }

    // Make sure the KisSelectionOptions widget exists so Sample Layers can sync.
    KisSelectionOptions *selOpts = selectionOptionWidget();
    if (!selOpts) {
        createOptionWidget();
        selOpts = selectionOptionWidget();
    }

    QMenu menu(button);
    QAction *header = menu.addAction(i18n("Remove BG"));
    header->setEnabled(false);
    menu.addSeparator();

    // -- Model list (exclusive, synced with the ComboBox) -------------------
    QActionGroup *modelGroup = new QActionGroup(&menu);
    modelGroup->setExclusive(true);
    for (const ModelEntry &entry : m_models) {
        if (!entry.available) {
            continue;
        }
        QAction *act = menu.addAction(entry.label);
        act->setCheckable(true);
        act->setChecked(entry.id == m_selectedModel);
        modelGroup->addAction(act);
        connect(act, &QAction::triggered, this, [this, id = entry.id]() {
            setModel(id);
        });
    }
    menu.addSeparator();

    // -- Output mode (exclusive) --------------------------------------------
    QActionGroup *modeGroup = new QActionGroup(&menu);
    modeGroup->setExclusive(true);
    struct ModeDef {
        QString text;
        OutputMode mode;
    };
    const ModeDef modeDefs[3] = {
        { i18n("Transparency Mask"), OutputMode::Mask },
        { i18n("Selection"), OutputMode::Selection },
        { i18n("Erase Background"), OutputMode::Erase },
    };
    for (int i = 0; i < 3; ++i) {
        QAction *act = menu.addAction(modeDefs[i].text);
        act->setCheckable(true);
        act->setChecked(static_cast<int>(m_outputMode) == i);
        modeGroup->addAction(act);
        const OutputMode mode = modeDefs[i].mode;
        connect(act, &QAction::triggered, this, [this, mode]() {
            setOutputMode(mode);
        });
    }
    menu.addSeparator();

    // -- Sample Layers (exclusive, synced with KisSelectionOptions) ---------
    QActionGroup *layerGroup = new QActionGroup(&menu);
    layerGroup->setExclusive(true);
    QAction *currentLayerAct = menu.addAction(i18n("Current Layer"));
    QAction *allLayersAct = menu.addAction(i18n("All Layers"));
    currentLayerAct->setCheckable(true);
    allLayersAct->setCheckable(true);
    layerGroup->addAction(currentLayerAct);
    layerGroup->addAction(allLayersAct);
    const KisSelectionOptions::ReferenceLayers curLayers =
        selOpts ? selOpts->referenceLayers() : KisSelectionOptions::CurrentLayer;
    currentLayerAct->setChecked(curLayers == KisSelectionOptions::CurrentLayer);
    allLayersAct->setChecked(curLayers == KisSelectionOptions::AllLayers);
    connect(currentLayerAct, &QAction::triggered, this, [selOpts]() {
        if (selOpts) {
            selOpts->setReferenceLayers(KisSelectionOptions::CurrentLayer);
        }
    });
    connect(allLayersAct, &QAction::triggered, this, [selOpts]() {
        if (selOpts) {
            selOpts->setReferenceLayers(KisSelectionOptions::AllLayers);
        }
    });
    menu.addSeparator();

    // -- Invert (checkable, synced with the option-widget checkbox) ---------
    QAction *invertAct = menu.addAction(i18n("Invert"));
    invertAct->setCheckable(true);
    invertAct->setChecked(m_invert);
    connect(invertAct, &QAction::toggled, this, [this](bool on) {
        m_invert = on;
        if (m_invertCheck) {
            m_invertCheck->setChecked(on);
        }
    });

    // -- Server connection ---------------------------------------------------
    menu.addSeparator();
    QAction *connAct = menu.addAction(m_connState == ConnState::Connected
                                          ? i18n("Server: Connected")
                                          : i18n("Server: Disconnected"));
    connAct->setEnabled(false);
    QAction *serverUrlAct = menu.addAction(i18n("ComfyUI Server URL..."));
    connect(serverUrlAct, &QAction::triggered,
            this, &KisToolRemoveBg::configureServerUrl);
    QAction *testAct = menu.addAction(i18n("Test Connection"));
    connect(testAct, &QAction::triggered,
            this, &KisToolRemoveBg::checkServerHealth);

    // -- Run Full Image / Free VRAM / Show Tool Options --------------------
    QAction *runAct = menu.addAction(i18n("Run Full Image"));
    connect(runAct, &QAction::triggered, this, &KisToolRemoveBg::runFullImage);
    QAction *freeAct = menu.addAction(i18n("Free VRAM"));
    connect(freeAct, &QAction::triggered, this, &KisToolRemoveBg::freeVram);
    menu.addSeparator();
    QAction *showAct = menu.addAction(i18n("Show Tool Options"));
    connect(showAct, &QAction::triggered, this, [this]() {
        KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
        if (!kisCanvas || !kisCanvas->viewManager()) {
            return;
        }
        KisMainWindow *mainWindow = kisCanvas->viewManager()->mainWindow();
        if (!mainWindow) {
            return;
        }
        if (QDockWidget *dock = mainWindow->findChild<QDockWidget *>(QStringLiteral("sharedtooldocker"))) {
            dock->show();
            dock->raise();
        }
    });

    menu.exec(button->mapToGlobal(pos));
}

// ---------------------------------------------------------------------------
// Server connection lamp / health
// ---------------------------------------------------------------------------

void KisToolRemoveBg::checkServerHealth()
{
    // The lazy GET /rmbg/models fetch doubles as the health check; drop any
    // stale in-flight reply and start a fresh one. handleModelsReply() drives
    // the green/red lamp.
    if (m_modelsReply) {
        QNetworkReply *stale = m_modelsReply;
        m_modelsReply = nullptr;
        stale->abort(); // its handler sees the mismatch and deletes it
    }
    m_modelsAttempted = false;
    setConnState(ConnState::Unknown); // grey lamp, "checking..." tooltip
    fetchModels();
}

void KisToolRemoveBg::configureServerUrl()
{
    QString newUrl;
    if (!AiServerConfig::promptServerUrl(m_optionWidget, &newUrl)) {
        return;
    }
    // URL changed: re-check the connection against the new server.
    checkServerHealth();
}

void KisToolRemoveBg::setConnState(ConnState state)
{
    m_connState = state;
    if (!m_connLamp) {
        return;
    }
    const QString url = AiServerConfig::serverBaseUrl();
    QString color;
    QString tooltip;
    switch (state) {
    case ConnState::Connected:
        color = QStringLiteral("#2ecc71");
        tooltip = i18n("Connected: %1").arg(url);
        break;
    case ConnState::Disconnected:
        color = QStringLiteral("#e74c3c");
        tooltip = i18n("Disconnected: %1").arg(url);
        break;
    case ConnState::Unknown:
    default:
        color = QStringLiteral("#888888");
        tooltip = i18n("Server: %1 (checking...)").arg(url);
        break;
    }
    m_connLamp->setStyleSheet(QStringLiteral("background-color: %1; border-radius: 5px;")
                                  .arg(color));
    m_connLamp->setToolTip(tooltip);
}

// ---------------------------------------------------------------------------
// Tool options widget -- native KisSelectionOptions plus a compact Remove BG
// section (exact Vision Tools / SAM select pattern).
// ---------------------------------------------------------------------------

QWidget *KisToolRemoveBg::createOptionWidget()
{
    if (m_optionWidget) {
        return m_optionWidget;
    }

    KisToolSelect::createOptionWidget();
    KisSelectionOptions *selectionWidget = selectionOptionWidget();
    if (!selectionWidget) {
        return nullptr;
    }

    QWidget *bgWidget = new QWidget(selectionWidget);
    QVBoxLayout *layout = new QVBoxLayout(bgWidget);
    layout->setContentsMargins(4, 4, 4, 4);
    layout->setSpacing(3);

    // Model combo box.
    QHBoxLayout *modelRow = new QHBoxLayout;
    modelRow->setSpacing(3);
    m_modelCombo = new QComboBox(bgWidget);
    connect(m_modelCombo,
            static_cast<void (QComboBox::*)(int)>(&QComboBox::currentIndexChanged),
            this, [this](int index) {
                if (index >= 0 && index < m_modelCombo->count()) {
                    m_selectedModel = m_modelCombo->itemData(index).toString();
                }
            });
    modelRow->addWidget(m_modelCombo, 1);
    layout->addLayout(modelRow);

    // Output mode buttons (Mask / Selection / Erase), checkable + exclusive.
    QHBoxLayout *modeRow = new QHBoxLayout;
    modeRow->setSpacing(3);
    const QString modeNames[3] = { i18n("Mask"), i18n("Selection"), i18n("Erase") };
    for (int i = 0; i < 3; ++i) {
        QToolButton *button = new QToolButton(bgWidget);
        button->setText(modeNames[i]);
        button->setCheckable(true);
        button->setChecked(static_cast<int>(m_outputMode) == i);
        connect(button, &QToolButton::clicked, this, [this, i]() {
            setOutputMode(static_cast<OutputMode>(i));
        });
        m_modeButtons[i] = button;
        modeRow->addWidget(button);
    }
    layout->addLayout(modeRow);

    // Compact control row: Invert + Run Full Image + Free VRAM.
    QHBoxLayout *controlRow = new QHBoxLayout;
    controlRow->setSpacing(3);
    m_invertCheck = new QCheckBox(i18n("Invert"), bgWidget);
    m_invertCheck->setChecked(m_invert);
    connect(m_invertCheck, &QCheckBox::toggled, this, [this](bool on) {
        m_invert = on;
    });
    controlRow->addWidget(m_invertCheck);
    QToolButton *runButton = new QToolButton(bgWidget);
    runButton->setText(i18n("Run Full Image"));
    connect(runButton, &QToolButton::clicked, this, &KisToolRemoveBg::runFullImage);
    controlRow->addWidget(runButton);
    QToolButton *freeButton = new QToolButton(bgWidget);
    freeButton->setText(i18n("Free VRAM"));
    connect(freeButton, &QToolButton::clicked, this, &KisToolRemoveBg::freeVram);
    controlRow->addWidget(freeButton);
    controlRow->addStretch(1);
    layout->addLayout(controlRow);

    // Status row: connection lamp + status text + server button.
    QHBoxLayout *statusRow = new QHBoxLayout;
    statusRow->setSpacing(4);
    m_connLamp = new QLabel(bgWidget);
    m_connLamp->setFixedSize(10, 10);
    statusRow->addWidget(m_connLamp);
    m_statusLabel = new QLabel(i18n("Ready"), bgWidget);
    m_statusLabel->setWordWrap(false);
    statusRow->addWidget(m_statusLabel, 1);
    QToolButton *serverButton = new QToolButton(bgWidget);
    serverButton->setText(i18n("Server..."));
    connect(serverButton, &QToolButton::clicked,
            this, &KisToolRemoveBg::configureServerUrl);
    statusRow->addWidget(serverButton);
    layout->addLayout(statusRow);
    setConnState(m_connState);

    m_progressBar = new QProgressBar(bgWidget);
    m_progressBar->setRange(0, 0);
    m_progressBar->setTextVisible(false);
    m_progressBar->setFixedHeight(6);
    m_progressBar->setVisible(false);
    layout->addWidget(m_progressBar);

    KisOptionCollectionWidgetWithHeader *bgSection =
        new KisOptionCollectionWidgetWithHeader(i18n("Remove BG"));
    bgSection->appendWidget("rmbgControls", bgWidget);
    selectionWidget->appendWidget("rmbgSection", bgSection);

    m_optionWidget = selectionWidget;

    // Populate the model combo now that it exists.
    rebuildModelCombo();
    return m_optionWidget;
}

void KisToolRemoveBg::setStatusText(const QString &text)
{
    if (m_statusLabel) {
        m_statusLabel->setText(text);
    }
}

void KisToolRemoveBg::setBusy(bool busy)
{
    m_busy = busy;
    if (m_progressBar) {
        m_progressBar->setVisible(busy);
    }
    resetCursorStyle();
}

void KisToolRemoveBg::showToast(const QString &text, int timeoutMs)
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        if (kisCanvas->viewManager()) {
            kisCanvas->viewManager()->showFloatingMessage(text, QIcon(), timeoutMs);
        }
    }
}