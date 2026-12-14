/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef KIS_TOOL_SAM_SELECT_H_
#define KIS_TOOL_SAM_SELECT_H_

#include <kis_tool_select_base.h>

#include <QImage>
#include <QPointF>
#include <QPointer>
#include <QRect>
#include <QRectF>
#include <QVector>

class KoPointerEvent;
class QCheckBox;
class QLabel;
class QNetworkAccessManager;
class QNetworkReply;
class QProgressBar;
class QToolButton;

/**
 * Interactive SAM 2.1 object selection on the Krita canvas, built on top of
 * Krita's native KisToolSelect base (Acly Vision Tools style).
 *
 * A short click sends a single positive point prompt; a hold-and-drag sends
 * a single box prompt. Shift (add), Alt (subtract), Shift+Alt (intersect)
 * and Ctrl+Alt (symmetric difference) are handled natively by
 * KisToolSelectBase, together with selection-outline moving and the
 * right-click selection context menu. The resolved SelectionAction is
 * snapshotted at mouse release, before endSelectInteraction(), so modifier
 * keys released while the HTTP request is in flight cannot change the
 * result. The async reply applies the returned mask with
 * KisSelectionToolHelper::selectPixelSelection() using that snapshot.
 */
class KisToolSamSelect : public KisToolSelect
{
    Q_OBJECT

public:
    explicit KisToolSamSelect(KoCanvasBase *canvas);
    ~KisToolSamSelect() override;

    void paint(QPainter &gc, const KoViewConverter &converter) override;

    void beginPrimaryAction(KoPointerEvent *event) override;
    void continuePrimaryAction(KoPointerEvent *event) override;
    void endPrimaryAction(KoPointerEvent *event) override;

    void keyPressEvent(QKeyEvent *event) override;

    QWidget *createOptionWidget() override;

public Q_SLOTS:
    void activate(const QSet<KoShape *> &shapes) override;
    void deactivate() override;

protected:
    void resetCursorStyle() override;

    bool isPixelOnly() const override { return true; }
    bool usesColorLabels() const override { return true; }

private Q_SLOTS:
    void slotImageUpdated(const QRect &rect);
    void showToolBoxMenu(const QPoint &pos);

private:
    struct Prompt {
        bool isBox {false};
        QPointF point;   // point prompt only
        QRectF rect;     // box prompt only
    };

    enum class RequestKind { None, SetImage, Predict, Unload };

    // -- gesture / prompt ------------------------------------------------------
    void submitPrompt(const Prompt &prompt, SelectionAction action);

    // -- networking -------------------------------------------------------------
    QRect currentImageBounds();
    QImage captureSourceImage(QRect &boundsOut);
    void cancelActiveRequest();
    void startSetImage();
    void sendPredict();
    void freeVram();
    void handleSetImageReply();
    void handlePredictReply();
    void handleUnloadReply();

    // -- selection ----------------------------------------------------------------
    void applyCandidate(int index, SelectionAction action);
    void updateCanvas();

    // -- option widget & feedback -------------------------------------------------
    void setStatusText(const QString &text);
    void setBusy(bool busy);
    void showToast(const QString &text, int timeoutMs = 2500);
    void refreshCandidateButtons();
    void reapplyActiveCandidate();

    // -- server connection lamp / health --------------------------------------
    enum class ConnState { Unknown, Connected, Disconnected };
    void checkServerHealth();
    void handleHealthReply();
    void configureServerUrl();
    void setConnState(ConnState state);

    // -- toolbox context menu ----------------------------------------------
    void setupToolBoxContextMenu(bool claimOwnership);
    void releaseToolBoxMenu();

    QNetworkAccessManager *m_nam;
    QNetworkReply *m_activeReply {nullptr};
    // Separate health-check reply so the lazy server probe never interferes
    // with the regular request bookkeeping in m_activeReply.
    QNetworkReply *m_healthReply {nullptr};
    ConnState m_connState {ConnState::Unknown};
    RequestKind m_activeRequest {RequestKind::None};
    // Set when a new prompt arrives while a request is in flight; the latest
    // pending prompt is sent as soon as the current request finishes
    // (request coalescing -- never pile up stale responses).
    bool m_predictDirty {false};

    QString m_sessionId;
    QRect m_encodedBounds;
    QRect m_pendingBounds;
    SampleLayersMode m_encodedSampleMode {SampleAllLayers};
    SampleLayersMode m_pendingSampleMode {SampleAllLayers};
    KisNodeWSP m_encodedNode;
    KisNodeWSP m_pendingNode;
    // True whenever the canvas or the reference-layer setting changed since
    // the last set_image upload; forces a re-encode before the next predict.
    bool m_imageDirty {true};

    // The single pending prompt (one point or one box) and the snapshotted
    // SelectionAction. The action is snapshotted in endPrimaryAction(),
    // before endSelectInteraction(), because the user has usually released
    // Shift/Alt by the time the HTTP reply returns.
    Prompt m_pendingPrompt;
    SelectionAction m_pendingAction {SELECTION_REPLACE};
    SelectionAction m_inflightAction {SELECTION_REPLACE};
    SelectionAction m_lastAppliedAction {SELECTION_REPLACE};

    // Live click-or-drag gesture: short click -> point, hold-and-drag -> box.
    bool m_dragging {false};
    bool m_dragExceededThreshold {false};
    QPointF m_dragStart;
    QRectF m_dragRect;
    QRectF m_rubberViewRect; // view-space area to repaint on rubber-band moves

    // Cached SAM 2.1 candidates from the last predict response.
    QVector<QImage> m_masks;   // Format_Grayscale8, image-bounds sized
    QVector<double> m_scores;
    int m_bestIndex {0};
    int m_activeCandidate {-1};

    bool m_busy {false};

    // Tool option widgets.
    QWidget *m_optionWidget {nullptr};
    QLabel *m_statusLabel {nullptr};
    QLabel *m_connLamp {nullptr};
    QProgressBar *m_progressBar {nullptr};
    QToolButton *m_candidateButtons[3] {nullptr, nullptr, nullptr};
    QCheckBox *m_invertCheck {nullptr};

    // Toolbox button + multi-view/multi-document menu ownership guard.
    QPointer<QToolButton> m_toolBoxButton;
    bool m_ownsToolBoxMenu {false};
};

#endif // KIS_TOOL_SAM_SELECT_H_