/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "SamSelectToolPlugin.h"

#include "KisToolSamSelect.h"

#include <klocalizedstring.h>
#include <kpluginfactory.h>

#include <KoToolBase.h>
#include <KoToolFactoryBase.h>
#include <KoToolManager.h>
#include <KoToolManager_p.h>
#include <KoToolRegistry.h>

#include <utility>

namespace {

const QString TOOL_ID = QStringLiteral("KritaShape/KisToolSamSelect");

class KisToolSamSelectFactory : public KoToolFactoryBase
{
public:
    KisToolSamSelectFactory()
        : KoToolFactoryBase(TOOL_ID)
    {
        setToolTip(i18n("SAM 2.1 Large Select"));
        setSection(ToolBoxSection::Select);
        // Built-in selection tools use priorities 0-15, so 100 keeps the
        // tool last in the Selections section.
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
// nothing written into the Krita install, no callbacks into Python. The tool
// works directly on the Krita canvas (point/box prompts, real marching-ants
// selection) once registered.
extern "C" Q_DECL_EXPORT void load_samselect_plugin()
{
    registerSamSelectTool();
    injectToolboxAction();
}

#include "SamSelectToolPlugin.moc"