/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "KisToolSamSelect.h"
#include "AiServerConfig.h"

#include <klocalizedstring.h>
#include <kundo2magicstring.h>

#include <KoPointerEvent.h>
#include <KoViewConverter.h>

#include <KisMainWindow.h>
#include <KisOptimizedBrushOutline.h>
#include <KisOptionCollectionWidget.h>
#include <KisViewManager.h>
#include <kis_canvas2.h>
#include <kis_cursor.h>
#include <kis_default_bounds.h>
#include <kis_image.h>
#include <kis_node.h>
#include <kis_paint_device.h>
#include <kis_pixel_selection.h>
#include <kis_processing_applicator.h>
#include <kis_selection_filters.h>
#include <kis_selection_options.h>
#include <kis_selection_tool_helper.h>

#include <QAction>
#include <QActionGroup>
#include <QBuffer>
#include <QCheckBox>
#include <QDockWidget>
#include <QFile>
#include <QHBoxLayout>
#include <QIcon>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QKeyEvent>
#include <QLabel>
#include <QLineF>
#include <QMenu>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QProgressBar>
#include <QTimer>
#include <QToolButton>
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

KisToolSamSelect::KisToolSamSelect(KoCanvasBase *canvas)
    : KisToolSelect(canvas,
                    KisCursor::load("tool_rectangular_selection_cursor.png", 6, 6),
                    i18n("SAM 2.1 Select"))
    , m_nam(new QNetworkAccessManager(this))
{
    setObjectName(QStringLiteral("tool_samselect"));
    // Attach the toolbox context menu as soon as the event loop runs, so the
    // right-click quick settings work even before the first left-click on the
    // canvas. Guarded and idempotent; activate() retries it as well.
    QTimer::singleShot(0, this, [this]() {
        setupToolBoxContextMenu(false);
    });
}

KisToolSamSelect::~KisToolSamSelect()
{
    releaseToolBoxMenu();
}

void KisToolSamSelect::activate(const QSet<KoShape *> &shapes)
{
    KisToolSelect::activate(shapes);
    // Claim/refresh the toolbox context menu on every activation: the active
    // document view always owns the menu of its own toolbox button.
    setupToolBoxContextMenu(true);
    // Lazily probe the server once per activation (skipped while a probe is
    // already in flight) to drive the green/red connection lamp.
    checkServerHealth();
    // Re-encode the SAM image whenever the canvas changes underneath us.
    if (const KisImageSP image = currentImage()) {
        connect(image.data(), SIGNAL(sigImageUpdated(QRect)),
                this, SLOT(slotImageUpdated(QRect)),
                Qt::UniqueConnection);
    }
}

void KisToolSamSelect::deactivate()
{
    if (const KisImageSP image = currentImage()) {
        disconnect(image.data(), SIGNAL(sigImageUpdated(QRect)),
                   this, SLOT(slotImageUpdated(QRect)));
    }
    // Cancel any in-flight request cleanly: its finished() handler compares
    // the reply against m_activeReply and ignores (then deletes) stale replies.
    cancelActiveRequest();
    m_dragging = false;
    m_dragExceededThreshold = false;
    m_rubberViewRect = QRectF();
    endSelectInteraction();
    setBusy(false);
    updateCanvas();
    KisToolSelect::deactivate();
}

void KisToolSamSelect::slotImageUpdated(const QRect &)
{
    m_imageDirty = true;
}

void KisToolSamSelect::cancelActiveRequest()
{
    // The in-flight reply (if any) keeps running, but its handler sees the
    // mismatched m_activeReply pointer, ignores the result and deletes the
    // reply via deleteLater(). No stale response can ever reach the UI.
    m_activeReply = nullptr;
    m_activeRequest = RequestKind::None;
    m_predictDirty = false;
}

// ---------------------------------------------------------------------------
// Painting -- only the live drag rectangle is ever drawn; there are no
// persistent markers or boxes on the canvas.
// ---------------------------------------------------------------------------

void KisToolSamSelect::paint(QPainter &gc, const KoViewConverter &converter)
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
// Pointer input -- one combined click-or-drag gesture. Short click (< 6 view
// px movement) becomes a single positive point prompt; hold-and-drag becomes
// a single box prompt. Shift/Alt combinations are handled natively by
// KisToolSelectBase and resolved via selectionAction() at release time.
// ---------------------------------------------------------------------------

void KisToolSamSelect::beginPrimaryAction(KoPointerEvent *event)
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

void KisToolSamSelect::continuePrimaryAction(KoPointerEvent *event)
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

void KisToolSamSelect::endPrimaryAction(KoPointerEvent *event)
{
    if (isMovingSelection()) {
        KisToolSelect::endPrimaryAction(event);
        return;
    }
    if (!m_dragging) {
        endSelectInteraction();
        return;
    }

    // Snapshot the selection action BEFORE ending the interaction: by the
    // time the HTTP reply returns, the user has usually released Shift/Alt.
    const SelectionAction action = selectionAction();
    const bool wasBox = m_dragExceededThreshold;
    const QPointF pixelPoint = convertToPixelCoord(event);

    m_dragging = false;
    m_dragExceededThreshold = false;
    if (!m_rubberViewRect.isEmpty()) {
        updateCanvasViewRect(m_rubberViewRect); // erase the rubber band
        m_rubberViewRect = QRectF();
    }
    endSelectInteraction();

    Prompt prompt;
    if (wasBox) {
        prompt.isBox = true;
        prompt.rect = QRectF(m_dragStart, pixelPoint).normalized();
    } else {
        prompt.isBox = false;
        prompt.point = m_dragStart;
    }
    submitPrompt(prompt, action);
}

void KisToolSamSelect::submitPrompt(const Prompt &prompt, SelectionAction action)
{
    m_pendingPrompt = prompt;
    m_pendingAction = action;
    if (m_activeRequest != RequestKind::None) {
        // Request coalescing: remember that a newer prompt arrived and fire
        // the latest one once the in-flight request finishes.
        m_predictDirty = true;
        return;
    }
    sendPredict();
}

// ---------------------------------------------------------------------------
// Keyboard
// ---------------------------------------------------------------------------

void KisToolSamSelect::keyPressEvent(QKeyEvent *event)
{
    switch (event->key()) {
    case Qt::Key_1:
    case Qt::Key_2:
    case Qt::Key_3: {
        const int index = event->key() - Qt::Key_1;
        if (index < m_masks.size()) {
            m_activeCandidate = index;
            applyCandidate(index, m_lastAppliedAction);
            refreshCandidateButtons();
        }
        return;
    }
    default:
        break;
    }
    KisToolSelect::keyPressEvent(event);
}

// ---------------------------------------------------------------------------
// Cursors
// ---------------------------------------------------------------------------

void KisToolSamSelect::resetCursorStyle()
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

QRect KisToolSamSelect::currentImageBounds()
{
    const KisImageSP image = currentImage();
    return image ? image->bounds() : QRect();
}

QImage KisToolSamSelect::captureSourceImage(QRect &boundsOut)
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

void KisToolSamSelect::startSetImage()
{
    QRect bounds;
    const QImage image = captureSourceImage(bounds);
    if (image.isNull() || bounds.isEmpty()) {
        m_predictDirty = false;
        setStatusText(i18n("No canvas image to analyze"));
        return;
    }
    QBuffer buffer;
    if (!buffer.open(QIODevice::WriteOnly) || !image.save(&buffer, "PNG")) {
        m_predictDirty = false;
        setStatusText(i18n("Failed to encode the canvas image"));
        return;
    }

    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl() + QStringLiteral("/sam2_interactive/set_image")));
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("image/png"));

    m_pendingBounds = bounds;
    m_pendingSampleMode = sampleLayersMode();
    m_pendingNode = currentNode();
    m_activeRequest = RequestKind::SetImage;
    m_activeReply = m_nam->post(request, buffer.data());
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handleSetImageReply);
    setBusy(true);
    setStatusText(i18n("Encoding image..."));
    showToast(i18n("SAM 2.1: encoding canvas..."), 2000);
}

void KisToolSamSelect::sendPredict()
{
    const QRect bounds = currentImageBounds();
    if (bounds.isEmpty()) {
        setStatusText(i18n("No open document"));
        return;
    }
    const SampleLayersMode sampleMode = sampleLayersMode();
    const bool layerChanged =
        (sampleMode == SampleCurrentLayer) && (currentNode() != KisNodeSP(m_encodedNode));
    if (m_sessionId.isEmpty() || bounds != m_encodedBounds || m_imageDirty
        || sampleMode != m_encodedSampleMode || layerChanged) {
        // Session missing or stale (image/bounds/layer changed): encode first.
        m_predictDirty = true;
        startSetImage();
        return;
    }

    // One prompt per request: either a single positive point or a single box.
    QJsonArray points;
    QJsonArray labels;
    QJsonArray box;
    if (m_pendingPrompt.isBox) {
        const QRectF rect = m_pendingPrompt.rect;
        box << rect.x() << rect.y() << rect.right() << rect.bottom();
    } else {
        points << QJsonArray{m_pendingPrompt.point.x(), m_pendingPrompt.point.y()};
        labels << 1;
    }

    QJsonObject body;
    body.insert(QStringLiteral("session_id"), m_sessionId);
    body.insert(QStringLiteral("points"), points);
    body.insert(QStringLiteral("labels"), labels);
    if (!box.isEmpty()) {
        body.insert(QStringLiteral("box"), box);
    }
    body.insert(QStringLiteral("multimask_output"), true);

    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl() + QStringLiteral("/sam2_interactive/predict")));
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));

    m_inflightAction = m_pendingAction;
    m_activeRequest = RequestKind::Predict;
    m_activeReply = m_nam->post(request, QJsonDocument(body).toJson(QJsonDocument::Compact));
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handlePredictReply);
    setBusy(true);
    setStatusText(i18n("SAM 2.1 predicting..."));
}

void KisToolSamSelect::freeVram()
{
    if (m_activeRequest != RequestKind::None) {
        return; // busy; do not interleave requests
    }
    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl() + QStringLiteral("/sam2_interactive/unload")));
    m_activeRequest = RequestKind::Unload;
    m_activeReply = m_nam->post(request, QByteArray());
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handleUnloadReply);
    setBusy(true);
    setStatusText(i18n("Freeing VRAM..."));
}

void KisToolSamSelect::checkServerHealth()
{
    if (m_healthReply) {
        return; // a probe is already in flight
    }
    setConnState(ConnState::Unknown); // grey lamp, "checking..." tooltip
    QNetworkRequest request(QUrl(AiServerConfig::serverBaseUrl()
                                 + QStringLiteral("/sam2_interactive/health")));
    m_healthReply = m_nam->get(request);
    connect(m_healthReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handleHealthReply);
}

void KisToolSamSelect::handleHealthReply()
{
    QNetworkReply *reply = qobject_cast<QNetworkReply *>(sender());
    if (!reply) {
        return;
    }
    if (reply != m_healthReply) {
        reply->deleteLater();
        return;
    }
    m_healthReply = nullptr;
    const QNetworkReply::NetworkError err = reply->error();
    const int httpStatus =
        reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
    reply->deleteLater();
    if (err == QNetworkReply::NoError && httpStatus == 200) {
        setConnState(ConnState::Connected);
    } else {
        setConnState(ConnState::Disconnected);
    }
}

void KisToolSamSelect::configureServerUrl()
{
    QString newUrl;
    if (!AiServerConfig::promptServerUrl(m_optionWidget, &newUrl)) {
        return;
    }
    // The URL changed: the encoded session belongs to the old server.
    m_sessionId.clear();
    m_imageDirty = true;
    checkServerHealth();
}

void KisToolSamSelect::setConnState(ConnState state)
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

void KisToolSamSelect::handleSetImageReply()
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
    const QNetworkReply::NetworkError err = reply->error();
    const QString errText = reply->errorString();
    const QByteArray payload = reply->readAll();
    reply->deleteLater();

    if (err != QNetworkReply::NoError) {
        setConnState(ConnState::Disconnected);
        m_predictDirty = false;
        setBusy(false);
        const QString msg = (httpStatus == 404)
                                ? i18n("SAM 2.1: restart ComfyUI (route 404)")
                                : i18n("SAM 2.1: ComfyUI unreachable (%1)").arg(errText);
        setStatusText(msg);
        showToast(msg, 4500);
        return;
    }
    setConnState(ConnState::Connected);
    const QJsonObject object = QJsonDocument::fromJson(payload).object();

    m_sessionId = object.value(QStringLiteral("session_id")).toString();
    m_encodedBounds = m_pendingBounds;
    m_encodedSampleMode = m_pendingSampleMode;
    m_encodedNode = m_pendingNode;
    if (m_sessionId.isEmpty()) {
        m_predictDirty = false;
        setBusy(false);
        setStatusText(i18n("ComfyUI returned no session id"));
        showToast(i18n("SAM 2.1: invalid server response"), 3500);
        return;
    }
    m_imageDirty = false;
    if (m_predictDirty) {
        m_predictDirty = false;
        sendPredict();
    } else {
        setBusy(false);
        setStatusText(i18n("Ready"));
    }
}

void KisToolSamSelect::handlePredictReply()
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
    reply->deleteLater();

    if (networkError != QNetworkReply::NoError) {
        setConnState(ConnState::Disconnected);
        if (httpStatus == 404) {
            // Session expired or evicted: re-encode the image and retry.
            m_sessionId.clear();
            m_predictDirty = true;
            startSetImage();
            return;
        }
        setBusy(false);
        const QString msg = i18n("ComfyUI error: %1").arg(errorText);
        setStatusText(msg);
        showToast(msg, 4000);
        return;
    }
    setConnState(ConnState::Connected);

    const QJsonObject object = QJsonDocument::fromJson(payload).object();
    const QJsonArray scoreArray = object.value(QStringLiteral("scores")).toArray();
    const QJsonArray maskArray = object.value(QStringLiteral("masks_png_b64")).toArray();

    m_scores.clear();
    m_masks.clear();
    for (const QJsonValue &score : scoreArray) {
        m_scores.append(score.toDouble());
    }
    for (const QJsonValue &mask : maskArray) {
        const QImage image = QImage::fromData(
            QByteArray::fromBase64(mask.toString().toLatin1()), "PNG");
        if (!image.isNull()) {
            m_masks.append(image.convertToFormat(QImage::Format_Grayscale8));
        }
    }
    if (m_masks.isEmpty()) {
        setBusy(false);
        setStatusText(i18n("SAM 2.1 returned no masks"));
        return;
    }
    // Keep scores and masks aligned.
    while (m_scores.size() > m_masks.size()) {
        m_scores.removeLast();
    }
    while (m_masks.size() > m_scores.size()) {
        m_masks.removeLast();
    }

    m_bestIndex = qBound(0, object.value(QStringLiteral("best_index")).toInt(),
                         static_cast<int>(m_masks.size()) - 1);
    m_activeCandidate = m_bestIndex;
    const double predictMs = object.value(QStringLiteral("predict_ms")).toDouble();
    setStatusText(i18n("SAM 2.1 · %1 ms").arg(QString::number(predictMs, 'f', 0)));
    // Apply with the action snapshotted at mouse release, never with the
    // live selectionAction(): the user may have released Shift/Alt already.
    m_lastAppliedAction = m_inflightAction;
    applyCandidate(m_bestIndex, m_inflightAction);
    refreshCandidateButtons();

    if (m_predictDirty) {
        m_predictDirty = false;
        sendPredict();
    } else {
        setBusy(false);
    }
}

void KisToolSamSelect::handleUnloadReply()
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
        m_sessionId.clear();
        setStatusText(i18n("VRAM freed"));
        showToast(i18n("SAM 2.1: VRAM freed"), 2000);
    } else {
        setStatusText(i18n("Free VRAM failed: %1").arg(errorText));
    }
}

// ---------------------------------------------------------------------------
// Selection application
// ---------------------------------------------------------------------------

void KisToolSamSelect::applyCandidate(int index, SelectionAction action)
{
    if (index < 0 || index >= m_masks.size()) {
        return;
    }
    const KisImageSP image = currentImage();
    if (!image) {
        return;
    }
    const QRect bounds = image->bounds();
    if (bounds.isEmpty()) {
        return;
    }

    QImage mask = m_masks.at(index);
    if (m_invertCheck && m_invertCheck->isChecked()) {
        QImage inverted = mask.convertToFormat(QImage::Format_Grayscale8);
        for (int y = 0; y < inverted.height(); ++y) {
            uchar *line = inverted.scanLine(y);
            for (int x = 0; x < inverted.width(); ++x) {
                line[x] = static_cast<uchar>(255 - line[x]);
            }
        }
        mask = inverted;
    }
    if (mask.size() != bounds.size()) {
        mask = mask.scaled(bounds.size(), Qt::IgnoreAspectRatio, Qt::FastTransformation);
    }

    KisPixelSelectionSP selection =
        new KisPixelSelection(new KisSelectionDefaultBounds(image->projection()));
    // writeBytes() expects tightly packed rows; constScanLine() may carry
    // Qt padding after the first width() bytes, so copy row by row.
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

    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas) {
        return;
    }
    KisProcessingApplicator applicator(image,
                                       currentNode(),
                                       KisProcessingApplicator::NO_IMAGE_UPDATES,
                                       KisImageSignalVector(),
                                       kundo2_i18n("SAM 2.1 Select"));
    KisSelectionToolHelper helper(kisCanvas, kundo2_i18n("SAM 2.1 Select"));
    helper.selectPixelSelection(applicator, selection, action);
    applicator.end();
}

void KisToolSamSelect::updateCanvas()
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        kisCanvas->updateCanvas();
    }
}

// ---------------------------------------------------------------------------
// Tool options widget -- native KisSelectionOptions plus a compact SAM 2.1
// section (exact Vision Tools pattern).
// ---------------------------------------------------------------------------

QWidget *KisToolSamSelect::createOptionWidget()
{
    if (m_optionWidget) {
        return m_optionWidget;
    }

    KisToolSelect::createOptionWidget();
    KisSelectionOptions *selectionWidget = selectionOptionWidget();
    if (!selectionWidget) {
        return nullptr;
    }
    // A different reference-layer setting changes what the SAM server sees.
    connect(selectionWidget, &KisSelectionOptions::referenceLayersChanged,
            this, [this](KisSelectionOptions::ReferenceLayers) {
                m_imageDirty = true;
            });

    QWidget *samWidget = new QWidget(selectionWidget);
    QVBoxLayout *layout = new QVBoxLayout(samWidget);
    layout->setContentsMargins(4, 4, 4, 4);
    layout->setSpacing(3);

    // Candidate row: 1 / 2 / 3 with live IoU scores.
    QHBoxLayout *candidateRow = new QHBoxLayout;
    candidateRow->setSpacing(3);
    for (int i = 0; i < 3; ++i) {
        QToolButton *button = new QToolButton(samWidget);
        button->setText(QString::number(i + 1));
        button->setCheckable(true);
        button->setEnabled(false);
        button->setFixedWidth(72);
        connect(button, &QToolButton::clicked, this, [this, i]() {
            m_activeCandidate = i;
            applyCandidate(i, m_lastAppliedAction);
            refreshCandidateButtons();
        });
        m_candidateButtons[i] = button;
        candidateRow->addWidget(button);
    }
    layout->addLayout(candidateRow);

    // Compact control row: Invert + Free VRAM.
    QHBoxLayout *controlRow = new QHBoxLayout;
    controlRow->setSpacing(3);
    m_invertCheck = new QCheckBox(i18n("Invert"), samWidget);
    connect(m_invertCheck, &QCheckBox::toggled,
            this, &KisToolSamSelect::reapplyActiveCandidate);
    controlRow->addWidget(m_invertCheck);
    QToolButton *freeButton = new QToolButton(samWidget);
    freeButton->setText(i18n("Free VRAM"));
    connect(freeButton, &QToolButton::clicked, this, &KisToolSamSelect::freeVram);
    controlRow->addWidget(freeButton);
    controlRow->addStretch(1);
    layout->addLayout(controlRow);

    // Status row: connection lamp + status text + server button.
    QHBoxLayout *statusRow = new QHBoxLayout;
    statusRow->setSpacing(4);
    m_connLamp = new QLabel(samWidget);
    m_connLamp->setFixedSize(10, 10);
    statusRow->addWidget(m_connLamp);
    m_statusLabel = new QLabel(i18n("Ready"), samWidget);
    m_statusLabel->setWordWrap(false);
    statusRow->addWidget(m_statusLabel, 1);
    QToolButton *serverButton = new QToolButton(samWidget);
    serverButton->setText(i18n("Server..."));
    connect(serverButton, &QToolButton::clicked,
            this, &KisToolSamSelect::configureServerUrl);
    statusRow->addWidget(serverButton);
    layout->addLayout(statusRow);
    setConnState(m_connState);

    m_progressBar = new QProgressBar(samWidget);
    m_progressBar->setRange(0, 0);
    m_progressBar->setTextVisible(false);
    m_progressBar->setFixedHeight(6);
    m_progressBar->setVisible(false);
    layout->addWidget(m_progressBar);

    KisOptionCollectionWidgetWithHeader *samSection =
        new KisOptionCollectionWidgetWithHeader(i18n("SAM 2.1"));
    samSection->appendWidget("sam2Controls", samWidget);
    selectionWidget->appendWidget("sam2Section", samSection);

    m_optionWidget = selectionWidget;
    return m_optionWidget;
}

void KisToolSamSelect::setStatusText(const QString &text)
{
    if (m_statusLabel) {
        m_statusLabel->setText(text);
    }
}

void KisToolSamSelect::setBusy(bool busy)
{
    m_busy = busy;
    if (m_progressBar) {
        m_progressBar->setVisible(busy);
    }
    resetCursorStyle();
}

void KisToolSamSelect::showToast(const QString &text, int timeoutMs)
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        if (kisCanvas->viewManager()) {
            kisCanvas->viewManager()->showFloatingMessage(text, QIcon(), timeoutMs);
        }
    }
}

void KisToolSamSelect::refreshCandidateButtons()
{
    for (int i = 0; i < 3; ++i) {
        QToolButton *button = m_candidateButtons[i];
        if (!button) {
            continue;
        }
        QString text = QString::number(i + 1);
        if (i < m_scores.size()) {
            text += QStringLiteral(" · %1").arg(m_scores.at(i), 0, 'f', 2);
        }
        button->setText(text);
        button->setEnabled(i < m_masks.size());
        button->setChecked(i == m_activeCandidate && m_activeCandidate < m_masks.size());
    }
}

void KisToolSamSelect::reapplyActiveCandidate()
{
    if (m_activeCandidate >= 0 && m_activeCandidate < m_masks.size()) {
        applyCandidate(m_activeCandidate, m_lastAppliedAction);
    }
}

// ---------------------------------------------------------------------------
// Toolbox-icon right-click quick settings menu (multi-view/multi-document safe)
// ---------------------------------------------------------------------------

void KisToolSamSelect::setupToolBoxContextMenu(bool claimOwnership)
{
    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas || !kisCanvas->viewManager()) {
        return;
    }
    KisMainWindow *mainWindow = kisCanvas->viewManager()->mainWindow();
    if (!mainWindow) {
        return;
    }
    // The toolbox button's objectName is the KoToolAction id, which equals the
    // factory id, which equals toolId() -- so this finds exactly our button.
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
            this, &KisToolSamSelect::showToolBoxMenu, Qt::UniqueConnection);
}

void KisToolSamSelect::releaseToolBoxMenu()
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

void KisToolSamSelect::showToolBoxMenu(const QPoint &pos)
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

    // Make sure the KisSelectionOptions widget exists so the Action / Sample
    // Layers entries can be synced with it.
    KisSelectionOptions *selOpts = selectionOptionWidget();
    if (!selOpts) {
        createOptionWidget();
        selOpts = selectionOptionWidget();
    }

    QMenu menu(button);
    QAction *header = menu.addAction(i18n("SAM 2.1 Select"));
    header->setEnabled(false);
    menu.addSeparator();

    // -- Selection action (exclusive, synced with KisSelectionOptions) -------
    if (selOpts) {
        QActionGroup *actionGroup = new QActionGroup(&menu);
        actionGroup->setExclusive(true);
        struct ActionDef {
            QString text;
            SelectionAction action;
        };
        const ActionDef actionDefs[4] = {
            { i18n("Replace"), SELECTION_REPLACE },
            { i18n("Add"), SELECTION_ADD },
            { i18n("Subtract"), SELECTION_SUBTRACT },
            { i18n("Intersect"), SELECTION_INTERSECT },
        };
        const SelectionAction current = selOpts->action();
        for (const ActionDef &def : actionDefs) {
            QAction *act = menu.addAction(def.text);
            act->setCheckable(true);
            act->setChecked(def.action == current);
            actionGroup->addAction(act);
            const SelectionAction action = def.action;
            connect(act, &QAction::triggered, this, [selOpts, action]() {
                selOpts->setAction(action);
            });
        }
        menu.addSeparator();
    }

    // -- Sample Layers (exclusive, synced with KisSelectionOptions) ----------
    if (selOpts) {
        QActionGroup *layerGroup = new QActionGroup(&menu);
        layerGroup->setExclusive(true);
        QAction *allLayersAct = menu.addAction(i18n("All Layers"));
        QAction *currentLayerAct = menu.addAction(i18n("Current Layer"));
        allLayersAct->setCheckable(true);
        currentLayerAct->setCheckable(true);
        layerGroup->addAction(allLayersAct);
        layerGroup->addAction(currentLayerAct);
        const KisSelectionOptions::ReferenceLayers curLayers = selOpts->referenceLayers();
        allLayersAct->setChecked(curLayers == KisSelectionOptions::AllLayers);
        currentLayerAct->setChecked(curLayers == KisSelectionOptions::CurrentLayer);
        connect(allLayersAct, &QAction::triggered, this, [selOpts]() {
            selOpts->setReferenceLayers(KisSelectionOptions::AllLayers);
        });
        connect(currentLayerAct, &QAction::triggered, this, [selOpts]() {
            selOpts->setReferenceLayers(KisSelectionOptions::CurrentLayer);
        });
        menu.addSeparator();
    }

    // -- Candidates (only when the last predict returned masks) -------------
    if (!m_masks.isEmpty()) {
        QAction *candHeader = menu.addAction(i18n("Candidates"));
        candHeader->setEnabled(false);
        QActionGroup *candGroup = new QActionGroup(&menu);
        candGroup->setExclusive(true);
        const int count = qMin(3, static_cast<int>(m_masks.size()));
        for (int i = 0; i < count; ++i) {
            QAction *act = menu.addAction(QStringLiteral("Candidate %1").arg(i + 1));
            act->setCheckable(true);
            act->setChecked(i == m_activeCandidate);
            candGroup->addAction(act);
            connect(act, &QAction::triggered, this, [this, i]() {
                m_activeCandidate = i;
                applyCandidate(i, m_lastAppliedAction);
                refreshCandidateButtons();
            });
        }
        menu.addSeparator();
    }

    // -- Invert (checkable, synced with the option-widget checkbox) ----------
    QAction *invertAct = menu.addAction(i18n("Invert"));
    invertAct->setCheckable(true);
    invertAct->setChecked(m_invertCheck && m_invertCheck->isChecked());
    connect(invertAct, &QAction::toggled, this, [this](bool on) {
        if (m_invertCheck) {
            m_invertCheck->setChecked(on); // fires reapplyActiveCandidate()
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
            this, &KisToolSamSelect::configureServerUrl);
    QAction *testAct = menu.addAction(i18n("Test Connection"));
    connect(testAct, &QAction::triggered,
            this, &KisToolSamSelect::checkServerHealth);

    // -- Free VRAM / Show Tool Options ---------------------------------------
    menu.addSeparator();
    QAction *freeAct = menu.addAction(i18n("Free VRAM"));
    connect(freeAct, &QAction::triggered, this, &KisToolSamSelect::freeVram);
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