/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef KIS_TOOL_REMOVE_BG_H_
#define KIS_TOOL_REMOVE_BG_H_

#include <kis_tool_select_base.h>

#include <QImage>
#include <QPointF>
#include <QPointer>
#include <QRect>
#include <QRectF>
#include <QVector>

class KoPointerEvent;
class QCheckBox;
class QComboBox;
class QLabel;
class QNetworkAccessManager;
class QNetworkReply;
class QProgressBar;
class QToolButton;

/**
 * Native background removal (BiRefNet / RMBG-2.0) on the Krita canvas, built
 * on top of Krita's native KisToolSelect base (Acly Vision Tools style).
 *
 * A short click (< 6 view px) sends the whole canvas/layer to the RMBG server;
 * a hold-and-drag (>= 6 view px) restricts the run to the dragged box. The
 * returned 8-bit soft alpha matte is applied in one of three output modes:
 *  - Transparency Mask (default, non-destructive KisTransparencyMask node),
 *  - Selection (live Krita selection via KisSelectionToolHelper),
 *  - Erase Background (destructive alpha multiply on the current layer).
 *
 * Like KisToolSamSelect, the resolved SelectionAction is snapshotted at mouse
 * release (before endSelectInteraction()) so modifier keys released while the
 * HTTP request is in flight cannot change the result.
 */
class KisToolRemoveBg : public KisToolSelect
{
    Q_OBJECT

public:
    explicit KisToolRemoveBg(KoCanvasBase *canvas);
    ~KisToolRemoveBg() override;

    void paint(QPainter &gc, const KoViewConverter &converter) override;

    void beginPrimaryAction(KoPointerEvent *event) override;
    void continuePrimaryAction(KoPointerEvent *event) override;
    void endPrimaryAction(KoPointerEvent *event) override;

    QWidget *createOptionWidget() override;

public Q_SLOTS:
    void activate(const QSet<KoShape *> &shapes) override;
    void deactivate() override;

protected:
    void resetCursorStyle() override;

    bool isPixelOnly() const override { return true; }
    bool usesColorLabels() const override { return true; }

private Q_SLOTS:
    void showToolBoxMenu(const QPoint &pos);

private:
    enum class OutputMode { Mask, Selection, Erase };
    enum class RequestKind { None, Run, Unload };
    enum class ConnState { Unknown, Connected, Disconnected };

    struct ModelEntry {
        QString id;
        QString label;
        bool available { true };
    };

    // -- gesture / request --------------------------------------------------
    void submitRequest(bool box, const QRectF &boxRect, SelectionAction action);
    void runFullImage();

    // -- networking ---------------------------------------------------------
    QRect currentImageBounds();
    QImage captureSourceImage(QRect &boundsOut);
    void cancelActiveRequest();
    void fetchModels();                 // GET  /rmbg/models
    void sendRun(const QRect *boxRect); // POST /rmbg/run (boxRect == null -> full image)
    void freeVram();                    // POST /rmbg/unload
    void handleModelsReply();
    void handleRunReply();
    void handleUnloadReply();
    void rebuildModelCombo();
    void loadDefaultModels();

    // -- matte application --------------------------------------------------
    KisPixelSelectionSP buildSelectionFromMatte(const QImage &matte,
                                                const QRect &matteBounds);
    void applyTransparencyMask(KisPixelSelectionSP selection,
                               const QString &modelLabel);
    void applySelection(KisPixelSelectionSP selection, SelectionAction action);
    void applyErase(const QImage &matte, const QRect &matteBounds);
    bool canEraseCurrentNode();
    void updateCanvas();

    // -- server connection lamp / health --------------------------------------
    void checkServerHealth();
    void configureServerUrl();
    void setConnState(ConnState state);

    // -- toolbox context menu ----------------------------------------------
    void setupToolBoxContextMenu(bool claimOwnership);
    void releaseToolBoxMenu();

    // -- option widget & feedback -----------------------------------------
    void setStatusText(const QString &text);
    void setBusy(bool busy);
    void showToast(const QString &text, int timeoutMs = 2500);
    void setModel(const QString &modelId);
    void setOutputMode(OutputMode mode);
    QString currentModelLabel() const;

    QNetworkAccessManager *m_nam;
    QNetworkReply *m_activeReply { nullptr };
    RequestKind m_activeRequest { RequestKind::None };
    // Separate reply for the lazy GET /rmbg/models fetch so it never blocks
    // or is blocked by a user-triggered run/unload request. It doubles as the
    // connection health check that drives the green/red lamp.
    QNetworkReply *m_modelsReply { nullptr };
    ConnState m_connState { ConnState::Unknown };

    // Model registry + current selection.
    QVector<ModelEntry> m_models;
    QString m_selectedModel { QStringLiteral("birefnet_hr") };
    bool m_modelsFetched { false };
    bool m_modelsAttempted { false };

    OutputMode m_outputMode { OutputMode::Mask };
    bool m_invert { false };

    // Pending run: full image or a box (image pixel coordinates). The
    // SelectionAction is snapshotted at mouse release, before
    // endSelectInteraction(), exactly like KisToolSamSelect.
    bool m_pendingBox { false };
    QRect m_pendingBoxRect;
    SelectionAction m_pendingAction { SELECTION_REPLACE };
    QRect m_pendingSourceBounds; // bounds of the captured source image

    // Live click-or-drag gesture: short click -> full image, hold-and-drag -> box.
    bool m_dragging { false };
    bool m_dragExceededThreshold { false };
    QPointF m_dragStart;
    QRectF m_dragRect;
    QRectF m_rubberViewRect; // view-space area to repaint on rubber-band moves

    bool m_busy { false };

    // Toolbox button + multi-view/multi-document menu ownership guard.
    QPointer<QToolButton> m_toolBoxButton;
    bool m_ownsToolBoxMenu { false };

    // Tool option widgets.
    QWidget *m_optionWidget { nullptr };
    QLabel *m_statusLabel { nullptr };
    QLabel *m_connLamp { nullptr };
    QProgressBar *m_progressBar { nullptr };
    QComboBox *m_modelCombo { nullptr };
    QCheckBox *m_invertCheck { nullptr };
    QToolButton *m_modeButtons[3] { nullptr, nullptr, nullptr }; // Mask/Selection/Erase
};

#endif // KIS_TOOL_REMOVE_BG_H_