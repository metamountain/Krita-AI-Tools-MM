/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "SamSelectToolPlugin.h"

#include <klocalizedstring.h>
#include <kpluginfactory.h>

#include <KoPointerEvent.h>
#include <KoToolBase.h>
#include <KoToolFactoryBase.h>
#include <KoToolManager.h>
#include <KoToolManager_p.h>
#include <KoToolRegistry.h>
#include <kis_tool.h>

#include <QPainter>
#include <QSet>
#include <QTimer>

#include <utility>

namespace {

const QString TOOL_ID = QStringLiteral("KritaShape/KisToolSamSelect");

// Callback stored by load_samselect_plugin(); invoked on the GUI thread.
void (*g_launchCb)() = nullptr;

/**
 * Passive launcher tool: paints nothing and ignores all pointer events.
 * When the user picks it in the toolbox, activate() schedules the Python
 * callback on the next event-loop turn and switches back to the previously
 * active tool, so clicking the button again always re-triggers activate().
 */
class KisToolSamSelect : public KoToolBase
{
    Q_OBJECT

public:
    explicit KisToolSamSelect(KoCanvasBase *canvas)
        : KoToolBase(canvas)
    {
    }

    void paint(QPainter &painter, const KoViewConverter &converter) override
    {
        Q_UNUSED(painter);
        Q_UNUSED(converter);
    }

    void mousePressEvent(KoPointerEvent *event) override
    {
        event->ignore();
    }

    void mouseMoveEvent(KoPointerEvent *event) override
    {
        event->ignore();
    }

    void mouseReleaseEvent(KoPointerEvent *event) override
    {
        event->ignore();
    }

public Q_SLOTS:
    void activate(const QSet<KoShape *> &shapes) override
    {
        KoToolBase::activate(shapes);
        if (!g_launchCb || m_launchPending) {
            return;
        }
        m_launchPending = true;
        // Defer to the event loop: never re-enter KoToolManager from inside
        // activate(), and never fire during tool startup. The context object
        // (this) cancels the timer if the tool is destroyed first.
        QTimer::singleShot(0, this, [this] {
            m_launchPending = false;
            if (g_launchCb) {
                g_launchCb();
            }
            // Return to the tool that was active before this launcher so the
            // toolbox button is free again and the next click on it
            // re-activates this tool (and re-triggers the callback).
            KoToolManager::instance()->switchBackRequested();
        });
    }

private:
    bool m_launchPending {false};
};

class KisToolSamSelectFactory : public KoToolFactoryBase
{
public:
    KisToolSamSelectFactory()
        : KoToolFactoryBase(TOOL_ID)
    {
        setToolTip(i18n("SAM 2.1 Large Select"));
        setSection(ToolBoxSection::Select);
        // End of the Selections section: built-in selection tools use
        // priorities 0-15, so 100 keeps the launcher last.
        setPriority(100);
        setIconName(QStringLiteral("sam2_select"));
        setActivationShapeId(KRITA_TOOL_ACTIVATION_ID);
    }

    ~KisToolSamSelectFactory() override
    {
    }

    KoToolBase *createTool(KoCanvasBase *canvas) override
    {
        return new KisToolSamSelect(canvas);
    }
};

// Registers the tool factory once, however the DLL got loaded.
void registerSamSelectTool()
{
    KoToolRegistry *registry = KoToolRegistry::instance();
    if (!registry->contains(TOOL_ID)) {
        registry->add(new KisToolSamSelectFactory());
    }
}

// KoToolManager builds its tool action list once, from the registry, when it
// is first used -- before Python plugins run. A tool registered later (our
// ctypes loader) is selectable via its action but gets no toolbox button
// unless its action is added to that list before the toolbox is built.
// Same approach as Acly's krita-vision-tools (injectTools). Guarded so a
// second call or an already-listed tool never adds a duplicate.
void injectToolboxAction()
{
    KoToolManager::Private *p = KoToolManager::instance()->priv();
    for (KoToolAction *action : std::as_const(p->toolActionList)) {
        if (action->id() == TOOL_ID) {
            return;
        }
    }
    if (KoToolFactoryBase *factory = KoToolRegistry::instance()->value(TOOL_ID)) {
        p->toolActionList.append(new KoToolAction(factory));
    }
}

} // namespace

K_PLUGIN_FACTORY_WITH_JSON(SamSelectToolPluginFactory, "kritatoolsamselect.json", registerPlugin<SamSelectToolPlugin>();)

SamSelectToolPlugin::SamSelectToolPlugin(QObject *parent, const QVariantList &)
    : QObject(parent)
{
    registerSamSelectTool();
}

SamSelectToolPlugin::~SamSelectToolPlugin()
{
}

// Entry point for the plugin-zip distribution: the sam2_select Python plugin
// loads this DLL with ctypes and calls this function -- no admin rights,
// nothing written into the Krita install. The callback is invoked (on the GUI
// thread) every time the user picks the toolbox launcher tool.
using LaunchCallback = void (*)();

extern "C" Q_DECL_EXPORT void load_samselect_plugin(LaunchCallback cb)
{
    g_launchCb = cb;
    registerSamSelectTool();
    injectToolboxAction();
}

#include "SamSelectToolPlugin.moc"