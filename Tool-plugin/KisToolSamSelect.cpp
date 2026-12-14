/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "KisToolSamSelect.h"

#include <klocalizedstring.h>
#include <kundo2magicstring.h>

#include <KoCanvasBase.h>
#include <KoPointerEvent.h>
#include <KoViewConverter.h>

#include <KisSelectionTags.h>
#include <kis_canvas2.h>
#include <kis_coordinates_converter.h>
#include <kis_cursor.h>
#include <kis_image.h>
#include <kis_input_manager.h>
#include <kis_node.h>
#include <kis_paint_device.h>
#include <kis_pixel_selection.h>
#include <kis_selection_filters.h>
#include <kis_selection_tool_helper.h>

#include <QBuffer>
#include <QCheckBox>
#include <QFile>
#include <QHBoxLayout>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QKeyEvent>
#include <QLabel>
#include <QLineF>
#include <QMouseEvent>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QNetworkRequest>
#include <QSpinBox>
#include <QTabletEvent>
#include <QToolButton>
#include <QVBoxLayout>
#include <QWidget>

namespace {

constexpr qreal kMarkerRadius = 7.0;      // view pixels
constexpr qreal kGlyphHalf = 3.5;         // view pixels
constexpr qreal kBoxDragThreshold = 6.0;  // view pixels before click becomes a box drag

void drawMarker(QPainter &gc, const QPointF &center, bool positive)
{
    gc.setRenderHint(QPainter::Antialiasing);
    const QColor fill = positive ? QColor(46, 204, 113) : QColor(231, 76, 60);
    gc.setPen(QPen(QColor(255, 255, 255), 2.0));
    gc.setBrush(fill);
    gc.drawEllipse(center, kMarkerRadius, kMarkerRadius);
    // White + (positive) or - (negative) glyph inside the marker.
    gc.setPen(QPen(Qt::white, 2.0));
    gc.drawLine(QPointF(center.x() - kGlyphHalf, center.y()),
                QPointF(center.x() + kGlyphHalf, center.y()));
    if (positive) {
        gc.drawLine(QPointF(center.x(), center.y() - kGlyphHalf),
                    QPointF(center.x(), center.y() + kGlyphHalf));
    }
}

void drawPromptBox(QPainter &gc, const QRectF &viewRect)
{
    gc.setPen(QPen(QColor(0, 190, 255), 2.0, Qt::DashLine));
    gc.setBrush(Qt::NoBrush);
    gc.drawRect(viewRect);
}

} // namespace

// ---------------------------------------------------------------------------
// Construction / activation
// ---------------------------------------------------------------------------

KisToolSamSelect::KisToolSamSelect(KoCanvasBase *canvas)
    : KisTool(canvas, KisCursor::crossCursor())
    , m_nam(new QNetworkAccessManager(this))
{
    setObjectName(QStringLiteral("tool_samselect"));
}

KisToolSamSelect::~KisToolSamSelect() = default;

void KisToolSamSelect::activate(const QSet<KoShape *> &shapes)
{
    KisTool::activate(shapes);
    // Right-click is bound to "Show Popup Widget" in Krita's default canvas
    // input profile and never reaches beginPrimaryAction; a priority event
    // filter on the input manager turns it into a negative point instead
    // (same pattern as KisToolOutlineBase).
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        if (KisInputManager *inputManager = kisCanvas->globalInputManager()) {
            inputManager->attachPriorityEventFilter(this);
        }
    }
}

void KisToolSamSelect::deactivate()
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        if (KisInputManager *inputManager = kisCanvas->globalInputManager()) {
            inputManager->detachPriorityEventFilter(this);
        }
    }
    // Cancel any in-flight request cleanly: its finished() handler compares
    // the reply against m_activeReply and ignores (then deletes) stale replies.
    cancelActiveRequest();
    m_dragging = false;
    m_dragExceededThreshold = false;
    m_rubberViewRect = QRectF();
    updateCanvas();
    KisTool::deactivate();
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
// Painting
// ---------------------------------------------------------------------------

void KisToolSamSelect::paint(QPainter &gc, const KoViewConverter &converter)
{
    Q_UNUSED(converter); // pixelToView() applies the converter internally
    for (const Prompt &prompt : m_prompts) {
        if (prompt.kind == Prompt::Point) {
            drawMarker(gc, pixelToView(prompt.pixel), prompt.positive);
        } else {
            drawPromptBox(gc, pixelToView(prompt.rect));
        }
    }
    if (m_dragging && m_dragExceededThreshold) {
        drawPromptBox(gc, pixelToView(m_dragRect));
    }
}

// ---------------------------------------------------------------------------
// Pointer input
// ---------------------------------------------------------------------------

void KisToolSamSelect::beginPrimaryAction(KoPointerEvent *event)
{
    const QPointF pixelPoint = convertToPixelCoord(event);
    if (event->button() == Qt::RightButton) {
        // Safety net: the priority event filter usually consumes right
        // clicks before they get here.
        addPromptPoint(pixelPoint, false, false);
        return;
    }
    if (event->modifiers() & Qt::AltModifier) {
        addPromptPoint(pixelPoint, false, false);
        return;
    }
    const bool additive = (event->modifiers() & Qt::ShiftModifier) != 0;
    startRubberBand(pixelPoint, additive);
}

void KisToolSamSelect::continuePrimaryAction(KoPointerEvent *event)
{
    if (!m_dragging) {
        return;
    }
    updateRubberBand(convertToPixelCoord(event));
}

void KisToolSamSelect::endPrimaryAction(KoPointerEvent *event)
{
    if (!m_dragging) {
        return;
    }
    finishRubberBand(convertToPixelCoord(event));
}

void KisToolSamSelect::beginAlternateAction(KoPointerEvent *event, AlternateAction action)
{
    if (action == ChangeSize) {
        // Shift+left click/drag arrives here via Krita's "Change Primary
        // Setting" binding: expand current selection (+ point or additive box).
        startRubberBand(convertToPixelCoord(event), true);
        return;
    }
    if (action == SampleFgImage) {
        // Ctrl+left click/drag: additive box/point.
        startRubberBand(convertToPixelCoord(event), true);
        return;
    }
    KisTool::beginAlternateAction(event, action);
}

void KisToolSamSelect::continueAlternateAction(KoPointerEvent *event, AlternateAction action)
{
    if ((action == ChangeSize || action == SampleFgImage) && m_dragging) {
        updateRubberBand(convertToPixelCoord(event));
        return;
    }
    KisTool::continueAlternateAction(event, action);
}

void KisToolSamSelect::endAlternateAction(KoPointerEvent *event, AlternateAction action)
{
    if ((action == ChangeSize || action == SampleFgImage) && m_dragging) {
        finishRubberBand(convertToPixelCoord(event));
        return;
    }
    KisTool::endAlternateAction(event, action);
}

bool KisToolSamSelect::eventFilter(QObject *obj, QEvent *event)
{
    Q_UNUSED(obj);
    if (event->type() == QEvent::MouseButtonPress ||
        event->type() == QEvent::MouseButtonDblClick) {
        QMouseEvent *mouseEvent = static_cast<QMouseEvent *>(event);
        if (mouseEvent->button() == Qt::RightButton) {
            addPromptAtWidgetPos(mouseEvent->position().toPoint(), false);
            return true;
        }
    } else if (event->type() == QEvent::TabletPress) {
        QTabletEvent *tabletEvent = static_cast<QTabletEvent *>(event);
        if (tabletEvent->button() == Qt::RightButton) {
            addPromptAtWidgetPos(tabletEvent->position().toPoint(), false);
            return true;
        }
    }
    return false;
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
            applyCandidate(index);
            refreshCandidateButtons();
        }
        return;
    }
    case Qt::Key_Backspace:
        popLastPrompt();
        return;
    case Qt::Key_Return:
    case Qt::Key_Enter:
        // Commit: clear the canvas markers, keep Krita's selection.
        clearPrompts();
        setStatusText(i18n("Selection committed"));
        updateCanvas();
        return;
    case Qt::Key_Escape:
        clearPrompts();
        cancelActiveRequest(); // a stale prediction must not re-apply after reset
        m_masks.clear();
        m_scores.clear();
        m_bestIndex = 0;
        m_activeCandidate = -1;
        refreshCandidateButtons();
        setStatusText(i18n("Ready"));
        updateCanvas();
        return;
    default:
        break;
    }
    KisTool::keyPressEvent(event);
}

// ---------------------------------------------------------------------------
// Prompt handling
// ---------------------------------------------------------------------------

void KisToolSamSelect::addPromptPoint(const QPointF &pixelPoint, bool positive, bool replaceExisting)
{
    if (replaceExisting && !m_prompts.isEmpty()) {
        m_prompts.clear();
        updateCanvas();
    }
    Prompt prompt;
    prompt.kind = Prompt::Point;
    prompt.pixel = pixelPoint;
    prompt.positive = positive;
    m_prompts.append(prompt);
    updateCanvasViewRect(pixelToView(QRectF(pixelPoint, QSizeF(1, 1))).adjusted(-12, -12, 12, 12));
    schedulePredict();
}

void KisToolSamSelect::addPromptAtWidgetPos(const QPoint &widgetPos, bool positive)
{
    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas) {
        return;
    }
    const QPointF docPoint = kisCanvas->coordinatesConverter()->widgetToDocument(QPointF(widgetPos));
    addPromptPoint(convertToPixelCoord(docPoint), positive, false);
}

void KisToolSamSelect::popLastPrompt()
{
    if (m_prompts.isEmpty()) {
        setStatusText(i18n("Nothing to remove"));
        return;
    }
    m_prompts.removeLast();
    updateCanvas();
    if (m_prompts.isEmpty()) {
        setStatusText(i18n("Ready"));
        return;
    }
    schedulePredict();
}

void KisToolSamSelect::clearPrompts()
{
    if (m_prompts.isEmpty() && !m_dragging) {
        return;
    }
    m_prompts.clear();
    m_dragging = false;
    m_dragExceededThreshold = false;
    m_rubberViewRect = QRectF();
    updateCanvas();
}

void KisToolSamSelect::startRubberBand(const QPointF &pixelPoint, bool additive)
{
    m_dragging = true;
    m_dragAdditive = additive;
    m_dragExceededThreshold = false;
    m_dragStart = pixelPoint;
    m_dragRect = QRectF(pixelPoint, QSizeF(0, 0));
    m_rubberViewRect = QRectF();
}

void KisToolSamSelect::updateRubberBand(const QPointF &pixelPoint)
{
    m_dragRect = QRectF(m_dragStart, pixelPoint).normalized();
    const QPointF v0 = pixelToView(m_dragStart);
    const QPointF v1 = pixelToView(pixelPoint);
    if (!m_dragExceededThreshold) {
        if (QLineF(v0, v1).length() < kBoxDragThreshold) {
            return;
        }
        m_dragExceededThreshold = true;
    }
    const QRectF newViewRect = pixelToView(m_dragRect).adjusted(-8, -8, 8, 8);
    updateCanvasViewRect(m_rubberViewRect.united(newViewRect));
    m_rubberViewRect = newViewRect;
}

void KisToolSamSelect::finishRubberBand(const QPointF &pixelPoint)
{
    const bool wasBox = m_dragExceededThreshold;
    const bool additive = m_dragAdditive;
    m_dragging = false;
    m_dragExceededThreshold = false;
    if (!m_rubberViewRect.isEmpty()) {
        updateCanvasViewRect(m_rubberViewRect); // erase the rubber band
        m_rubberViewRect = QRectF();
    }

    if (!wasBox) {
        // Plain click -> immediate new selection; Shift+click -> expand (+).
        addPromptPoint(m_dragStart, true, !additive);
        return;
    }

    const QRectF rect = QRectF(m_dragStart, pixelPoint).normalized();
    if (!additive && !m_prompts.isEmpty()) {
        m_prompts.clear();
        updateCanvas();
    }
    Prompt prompt;
    prompt.kind = Prompt::Box;
    prompt.rect = rect;
    m_prompts.append(prompt);
    updateCanvasViewRect(pixelToView(rect).adjusted(-8, -8, 8, 8));
    schedulePredict();
}

// ---------------------------------------------------------------------------
// Networking
// ---------------------------------------------------------------------------

QString KisToolSamSelect::serverBaseUrl()
{
    // ComfyUI URL from the AI Diffusion docker settings, same file the
    // ai_diffusion plugin writes: %APPDATA%\krita\ai_diffusion\settings.json
    const QByteArray appData = qgetenv("APPDATA");
    if (!appData.isEmpty()) {
        const QString path = QString::fromLocal8Bit(appData)
                             + QStringLiteral("/krita/ai_diffusion/settings.json");
        QFile file(path);
        if (file.open(QIODevice::ReadOnly)) {
            const QJsonObject object = QJsonDocument::fromJson(file.readAll()).object();
            QString url = object.value(QStringLiteral("server_url")).toString().trimmed();
            while (url.endsWith(QLatin1Char('/'))) {
                url.chop(1);
            }
            if (!url.isEmpty()) {
                return url;
            }
        }
    }
    return QStringLiteral("http://192.168.188.114:8188");
}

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
    if (m_source == SourceMode::Layer) {
        KisNodeSP node = currentNode();
        if (node) {
            device = node->projection();
            if (!device) {
                device = node->paintDevice();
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
        setStatusText(i18n("No canvas image to analyze"));
        return;
    }
    QBuffer buffer;
    if (!buffer.open(QIODevice::WriteOnly) || !image.save(&buffer, "PNG")) {
        setStatusText(i18n("Failed to encode the canvas image"));
        return;
    }
    QJsonObject body;
    body.insert(QStringLiteral("image_base64"),
                QString::fromLatin1(buffer.data().toBase64()));

    QNetworkRequest request(QUrl(serverBaseUrl() + QStringLiteral("/sam2_interactive/set_image")));
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));

    m_pendingBounds = bounds;
    m_pendingSource = m_source;
    m_activeRequest = RequestKind::SetImage;
    m_activeReply = m_nam->post(request, QJsonDocument(body).toJson(QJsonDocument::Compact));
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handleSetImageReply);
    setStatusText(i18n("Encoding image..."));
}

void KisToolSamSelect::schedulePredict()
{
    if (m_activeRequest != RequestKind::None) {
        // Request coalescing: remember that the prompt state changed and
        // fire the latest prompts once the in-flight request finishes.
        m_predictDirty = true;
        return;
    }
    sendPredict();
}

void KisToolSamSelect::sendPredict()
{
    const QRect bounds = currentImageBounds();
    if (bounds.isEmpty()) {
        setStatusText(i18n("No open document"));
        return;
    }
    if (m_sessionId.isEmpty() || bounds != m_encodedBounds || m_source != m_encodedSource) {
        // Session missing or stale (image/bounds/source changed): encode first.
        m_predictDirty = true;
        startSetImage();
        return;
    }
    if (m_prompts.isEmpty()) {
        setStatusText(i18n("Add a point or a box first"));
        return;
    }

    QJsonArray points;
    QJsonArray labels;
    QRectF box;
    bool hasBox = false;
    for (const Prompt &prompt : m_prompts) {
        if (prompt.kind == Prompt::Point) {
            points.append(QJsonArray{prompt.pixel.x(), prompt.pixel.y()});
            labels.append(prompt.positive ? 1 : 0);
        } else {
            box = prompt.rect;
            hasBox = true;
        }
    }

    QJsonObject body;
    body.insert(QStringLiteral("session_id"), m_sessionId);
    body.insert(QStringLiteral("points"), points);
    body.insert(QStringLiteral("labels"), labels);
    if (hasBox) {
        body.insert(QStringLiteral("box"),
                    QJsonArray{box.x(), box.y(), box.right(), box.bottom()});
    }
    body.insert(QStringLiteral("multimask_output"), true);

    QNetworkRequest request(QUrl(serverBaseUrl() + QStringLiteral("/sam2_interactive/predict")));
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));

    m_activeRequest = RequestKind::Predict;
    m_activeReply = m_nam->post(request, QJsonDocument(body).toJson(QJsonDocument::Compact));
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handlePredictReply);
    setStatusText(i18n("SAM 2.1 predicting..."));
}

void KisToolSamSelect::freeVram()
{
    if (m_activeRequest != RequestKind::None) {
        return; // busy; do not interleave requests
    }
    QNetworkRequest request(QUrl(serverBaseUrl() + QStringLiteral("/sam2_interactive/unload")));
    m_activeRequest = RequestKind::Unload;
    m_activeReply = m_nam->post(request, QByteArray());
    connect(m_activeReply, &QNetworkReply::finished,
            this, &KisToolSamSelect::handleUnloadReply);
    setStatusText(i18n("Freeing VRAM..."));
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

    if (reply->error() != QNetworkReply::NoError) {
        setStatusText(i18n("Cannot reach ComfyUI: %1").arg(reply->errorString()));
        reply->deleteLater();
        return;
    }
    const QJsonObject object = QJsonDocument::fromJson(reply->readAll()).object();
    reply->deleteLater();

    m_sessionId = object.value(QStringLiteral("session_id")).toString();
    m_encodedBounds = m_pendingBounds;
    m_encodedSource = m_pendingSource;
    if (m_sessionId.isEmpty()) {
        setStatusText(i18n("ComfyUI returned no session id"));
        return;
    }
    if (m_predictDirty) {
        m_predictDirty = false;
        sendPredict();
    } else {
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
        if (httpStatus == 404) {
            // Session expired or evicted: re-encode the image and retry.
            m_sessionId.clear();
            schedulePredict();
            return;
        }
        setStatusText(i18n("ComfyUI error: %1").arg(errorText));
        return;
    }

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
                         m_masks.size() - 1);
    m_activeCandidate = m_bestIndex;
    const double predictMs = object.value(QStringLiteral("predict_ms")).toDouble();
    setStatusText(i18n("SAM 2.1 · %1 ms").arg(QString::number(predictMs, 'f', 0)));
    applyCandidate(m_bestIndex);
    refreshCandidateButtons();

    if (m_predictDirty) {
        m_predictDirty = false;
        sendPredict();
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
    const bool ok = reply->error() == QNetworkReply::NoError;
    const QString errorText = reply->errorString();
    reply->deleteLater();
    if (ok) {
        m_sessionId.clear();
        setStatusText(i18n("VRAM freed"));
    } else {
        setStatusText(i18n("Free VRAM failed: %1").arg(errorText));
    }
}

// ---------------------------------------------------------------------------
// Selection application
// ---------------------------------------------------------------------------

void KisToolSamSelect::applyCandidate(int index)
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
    if (m_invert) {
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

    KisPixelSelectionSP selection = new KisPixelSelection();
    // writeBytes() expects tightly packed rows; constScanLine() may carry
    // Qt padding after the first width() bytes, so copy row by row.
    for (int y = 0; y < mask.height(); ++y) {
        const uchar *row = mask.constScanLine(y);
        selection->writeBytes(row, bounds.x(), bounds.y() + y, mask.width(), 1);
    }

    if (m_feather > 0) {
        KisFeatherSelectionFilter feather(m_feather);
        feather.process(selection, QRect(bounds.x(), bounds.y(), mask.width(), mask.height()));
    }

    KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas());
    if (!kisCanvas) {
        return;
    }
    KisSelectionToolHelper helper(kisCanvas, kundo2_i18n("SAM 2.1 Select"));
    SelectionAction action = SELECTION_REPLACE;
    switch (m_applyMode) {
    case ApplyMode::Add:       action = SELECTION_ADD;       break;
    case ApplyMode::Subtract:  action = SELECTION_SUBTRACT;  break;
    case ApplyMode::Intersect: action = SELECTION_INTERSECT; break;
    case ApplyMode::Replace:   action = SELECTION_REPLACE;   break;
    }
    helper.selectPixelSelection(selection, action);
}

void KisToolSamSelect::updateCanvas()
{
    if (KisCanvas2 *kisCanvas = qobject_cast<KisCanvas2 *>(canvas())) {
        kisCanvas->updateCanvas();
    }
}

// ---------------------------------------------------------------------------
// Tool options widget
// ---------------------------------------------------------------------------

QWidget *KisToolSamSelect::createOptionWidget()
{
    if (m_optionWidget) {
        return m_optionWidget;
    }

    QWidget *widget = new QWidget;
    widget->setObjectName(QStringLiteral("samselect_options"));
    QVBoxLayout *layout = new QVBoxLayout(widget);
    layout->setContentsMargins(4, 4, 4, 4);
    layout->setSpacing(3);

    // Candidate row: 1 / 2 / 3 with live IoU scores.
    QHBoxLayout *candidateRow = new QHBoxLayout;
    candidateRow->setSpacing(3);
    for (int i = 0; i < 3; ++i) {
        QToolButton *button = new QToolButton(widget);
        button->setText(QString::number(i + 1));
        button->setCheckable(true);
        button->setEnabled(false);
        button->setFixedWidth(72);
        connect(button, &QToolButton::clicked, this, [this, i]() {
            m_activeCandidate = i;
            applyCandidate(i);
            refreshCandidateButtons();
        });
        m_candidateButtons[i] = button;
        candidateRow->addWidget(button);
    }
    layout->addLayout(candidateRow);

    // Selection mode row.
    QHBoxLayout *modeRow = new QHBoxLayout;
    modeRow->setSpacing(3);
    const char *const modeNames[4] = {"Replace", "Add", "Subtract", "Intersect"};
    for (int i = 0; i < 4; ++i) {
        QToolButton *button = new QToolButton(widget);
        button->setText(QString::fromUtf8(modeNames[i]));
        button->setCheckable(true);
        button->setChecked(i == 0);
        connect(button, &QToolButton::clicked, this, [this, i]() {
            m_applyMode = static_cast<ApplyMode>(i);
            for (int j = 0; j < 4; ++j) {
                m_applyModeButtons[j]->setChecked(j == i);
            }
        });
        m_applyModeButtons[i] = button;
        modeRow->addWidget(button);
    }
    layout->addLayout(modeRow);

    // Source row: Merged / Layer (click = point, hold-drag = box automatically).
    QHBoxLayout *sourceRow = new QHBoxLayout;
    sourceRow->setSpacing(3);
    const char *const sourceNames[2] = {"Merged", "Layer"};
    for (int i = 0; i < 2; ++i) {
        QToolButton *button = new QToolButton(widget);
        button->setText(QString::fromUtf8(sourceNames[i]));
        button->setCheckable(true);
        button->setChecked(i == 0);
        connect(button, &QToolButton::clicked, this, [this, i]() {
            m_source = (i == 0) ? SourceMode::Merged : SourceMode::Layer;
            m_sourceModeButtons[0]->setChecked(i == 0);
            m_sourceModeButtons[1]->setChecked(i == 1);
            // A different source invalidates the encoded session.
            m_sessionId.clear();
        });
        m_sourceModeButtons[i] = button;
        sourceRow->addWidget(button);
    }
    sourceRow->addStretch(1);
    layout->addLayout(sourceRow);

    // Polish row: Invert + Feather.
    QHBoxLayout *polishRow = new QHBoxLayout;
    polishRow->setSpacing(3);
    m_invertCheck = new QCheckBox(i18n("Invert"), widget);
    connect(m_invertCheck, &QCheckBox::toggled, this, &KisToolSamSelect::reapplyActiveCandidate);
    polishRow->addWidget(m_invertCheck);
    polishRow->addWidget(new QLabel(i18n("Feather"), widget));
    m_featherSpin = new QSpinBox(widget);
    m_featherSpin->setRange(0, 30);
    m_featherSpin->setSuffix(QStringLiteral(" px"));
    m_featherSpin->setFixedWidth(70);
    connect(m_featherSpin, QOverload<int>::of(&QSpinBox::valueChanged),
            this, &KisToolSamSelect::reapplyActiveCandidate);
    polishRow->addWidget(m_featherSpin);
    polishRow->addStretch(1);
    layout->addLayout(polishRow);

    // Action row: Clear, Free VRAM.
    QHBoxLayout *actionRow = new QHBoxLayout;
    actionRow->setSpacing(3);
    QToolButton *clearButton = new QToolButton(widget);
    clearButton->setText(i18n("Clear"));
    connect(clearButton, &QToolButton::clicked, this, [this]() {
        clearPrompts();
        cancelActiveRequest(); // a stale prediction must not re-apply after Clear
        m_masks.clear();
        m_scores.clear();
        m_bestIndex = 0;
        m_activeCandidate = -1;
        refreshCandidateButtons();
        setStatusText(i18n("Ready"));
    });
    actionRow->addWidget(clearButton);
    QToolButton *freeButton = new QToolButton(widget);
    freeButton->setText(i18n("Free VRAM"));
    connect(freeButton, &QToolButton::clicked, this, &KisToolSamSelect::freeVram);
    actionRow->addWidget(freeButton);
    actionRow->addStretch(1);
    layout->addLayout(actionRow);

    m_statusLabel = new QLabel(i18n("Ready"), widget);
    m_statusLabel->setWordWrap(false);
    layout->addWidget(m_statusLabel);

    layout->addStretch(1);
    m_optionWidget = widget;
    return widget;
}

void KisToolSamSelect::setStatusText(const QString &text)
{
    if (m_statusLabel) {
        m_statusLabel->setText(text);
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
    if (m_invertCheck) {
        m_invert = m_invertCheck->isChecked();
    }
    if (m_featherSpin) {
        m_feather = m_featherSpin->value();
    }
    if (m_activeCandidate >= 0 && m_activeCandidate < m_masks.size()) {
        applyCandidate(m_activeCandidate);
    }
}