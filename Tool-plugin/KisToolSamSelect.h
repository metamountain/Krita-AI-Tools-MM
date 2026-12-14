/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef KIS_TOOL_SAM_SELECT_H_
#define KIS_TOOL_SAM_SELECT_H_

#include "kis_tool.h"

#include <QImage>
#include <QPointF>
#include <QRect>
#include <QRectF>
#include <QVector>

class KoPointerEvent;
class QCheckBox;
class QLabel;
class QNetworkAccessManager;
class QNetworkReply;
class QProgressBar;
class QSpinBox;
class QToolButton;
class QWidget;

/**
 * Interactive SAM 2.1 object selection, directly on the Krita canvas.
 *
 * Plain click selects immediately at that point (new selection).
 * Hold-and-drag selects immediately inside the drawn box (new selection).
 * Shift+click (or Shift+drag) expands the current selection with a + prompt.
 * Alt+click or right-click shrinks/subtracts with a - prompt.
 * Every prompt change is sent asynchronously to the ComfyUI SAM 2 backend,
 * which returns three cached multimask candidates; 1/2/3 switches between
 * them instantaneously and updates Krita's real marching-ants selection.
 */
class KisToolSamSelect : public KisTool
{
    Q_OBJECT

public:
    explicit KisToolSamSelect(KoCanvasBase *canvas);
    ~KisToolSamSelect() override;

    void paint(QPainter &gc, const KoViewConverter &converter) override;

    void beginPrimaryAction(KoPointerEvent *event) override;
    void continuePrimaryAction(KoPointerEvent *event) override;
    void endPrimaryAction(KoPointerEvent *event) override;

    // Krita's canvas input settings intercept Ctrl+click ("Sample
    // Foreground Image") and Shift+click ("Change Size") before they
    // reach beginPrimaryAction, so the box drag and the Shift+click
    // point are implemented as alternate actions (same pattern as
    // KisToolCloneStamp).
    void beginAlternateAction(KoPointerEvent *event, AlternateAction action) override;
    void continueAlternateAction(KoPointerEvent *event, AlternateAction action) override;
    void endAlternateAction(KoPointerEvent *event, AlternateAction action) override;

    void keyPressEvent(QKeyEvent *event) override;

    // Right-click is bound to "Show Popup Widget" in Krita's default
    // canvas input profile, so it never reaches beginPrimaryAction.
    // A priority event filter on the canvas input manager (same pattern
    // as KisToolOutlineBase) turns it into a negative point instead.
    bool eventFilter(QObject *obj, QEvent *event) override;

    QWidget *createOptionWidget() override;

public Q_SLOTS:
    void activate(const QSet<KoShape *> &shapes) override;
    void deactivate() override;

private:
    struct Prompt {
        enum Kind { Point, Box };
        Kind kind;
        QPointF pixel;   // Point only
        QRectF rect;     // Box only
        bool positive;   // Point only
    };

    enum class SourceMode { Merged, Layer };
    enum class ApplyMode { Replace, Add, Subtract, Intersect };
    enum class RequestKind { None, SetImage, Predict, Unload };
    enum class DragOp { Normal, ShiftAdd, AltSubtract };

    // -- prompts ------------------------------------------------------------
    bool widgetPosToPixel(const QPointF &widgetPos, QPointF &pixelOut);
    void addPromptPoint(const QPointF &pixelPoint, bool positive, bool replaceExisting = false);
    void addPromptAtWidgetPos(const QPointF &widgetPos, bool positive);
    void popLastPrompt();
    void clearPrompts();
    void startRubberBand(const QPointF &pixelPoint, DragOp op);
    void updateRubberBand(const QPointF &pixelPoint);
    void finishRubberBand(const QPointF &pixelPoint);

    // -- networking -----------------------------------------------------------
    static QString serverBaseUrl();
    QRect currentImageBounds();
    QImage captureSourceImage(QRect &boundsOut);
    void cancelActiveRequest();
    void startSetImage();
    void schedulePredict();
    void sendPredict();
    void freeVram();
    void handleSetImageReply();
    void handlePredictReply();
    void handleUnloadReply();

    // -- selection ------------------------------------------------------------
    void applyCandidate(int index);
    void updateCanvas();

    // -- option widget & feedback -----------------------------------------------
    void setStatusText(const QString &text);
    void setBusy(bool busy);
    void showToast(const QString &text, int timeoutMs = 2500);
    void refreshCandidateButtons();
    void reapplyActiveCandidate();

    QNetworkAccessManager *m_nam;
    QNetworkReply *m_activeReply {nullptr};
    RequestKind m_activeRequest {RequestKind::None};
    // Set when prompts change while a request is in flight; the latest
    // prompt state is sent as soon as the current request finishes
    // (request coalescing -- never pile up stale responses).
    bool m_predictDirty {false};

    QString m_sessionId;
    QRect m_encodedBounds;
    SourceMode m_encodedSource {SourceMode::Merged};
    QRect m_pendingBounds;
    SourceMode m_pendingSource {SourceMode::Merged};

    QVector<Prompt> m_prompts;

    // Live click-or-drag gesture: short click -> point, hold-and-drag -> box.
    bool m_dragging {false};
    bool m_filterDragging {false};
    DragOp m_dragOp {DragOp::Normal};
    bool m_dragExceededThreshold {false};
    QPointF m_dragStart;
    QRectF m_dragRect;
    QRectF m_rubberViewRect; // view-space area to repaint on rubber-band moves

    // Per-gesture boolean override for Shift+drag (Add) and Alt+drag (Subtract).
    bool m_overrideApplyMode {false};
    ApplyMode m_overrideApplyValue {ApplyMode::Replace};

    // Cached SAM 2.1 candidates from the last predict response.
    QVector<QImage> m_masks;   // Format_Grayscale8, image-bounds sized
    QVector<double> m_scores;
    int m_bestIndex {0};
    int m_activeCandidate {-1};

    // Tool options.
    SourceMode m_source {SourceMode::Merged};
    ApplyMode m_applyMode {ApplyMode::Replace};
    bool m_invert {false};
    int m_feather {0};

    QWidget *m_optionWidget {nullptr};
    QLabel *m_statusLabel {nullptr};
    QProgressBar *m_progressBar {nullptr};
    QToolButton *m_candidateButtons[3] {nullptr, nullptr, nullptr};
    QToolButton *m_applyModeButtons[4] {nullptr, nullptr, nullptr, nullptr};
    QToolButton *m_sourceModeButtons[2] {nullptr, nullptr};
    QCheckBox *m_invertCheck {nullptr};
    QSpinBox *m_featherSpin {nullptr};
};

#endif // KIS_TOOL_SAM_SELECT_H_