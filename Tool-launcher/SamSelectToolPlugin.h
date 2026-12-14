/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef SAM_SELECT_TOOL_PLUGIN_H_
#define SAM_SELECT_TOOL_PLUGIN_H_

#include <QObject>
#include <QVariant>

class SamSelectToolPlugin : public QObject
{
    Q_OBJECT
public:
    SamSelectToolPlugin(QObject *parent, const QVariantList &);
    ~SamSelectToolPlugin() override;
};

#endif // SAM_SELECT_TOOL_PLUGIN_H_