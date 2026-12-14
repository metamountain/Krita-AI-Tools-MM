/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "AiServerConfig.h"

#include <klocalizedstring.h>

#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QInputDialog>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLineEdit>

namespace {

QString settingsDirPath()
{
    const QByteArray appData = qgetenv("APPDATA");
    if (appData.isEmpty()) {
        return QString();
    }
    return QString::fromLocal8Bit(appData) + QStringLiteral("/krita/ai_tools_mm");
}

QString settingsFilePath()
{
    const QString dir = settingsDirPath();
    if (dir.isEmpty()) {
        return QString();
    }
    return dir + QStringLiteral("/settings.json");
}

QString legacySettingsFilePath()
{
    const QByteArray appData = qgetenv("APPDATA");
    if (appData.isEmpty()) {
        return QString();
    }
    return QString::fromLocal8Bit(appData)
           + QStringLiteral("/krita/ai_diffusion/settings.json");
}

QString readStoredUrl(const QString &path)
{
    if (path.isEmpty()) {
        return QString();
    }
    QFile file(path);
    if (!file.open(QIODevice::ReadOnly)) {
        return QString();
    }
    const QJsonObject object = QJsonDocument::fromJson(file.readAll()).object();
    return object.value(QStringLiteral("server_url")).toString().trimmed();
}

QString stripTrailingSlashes(QString url)
{
    while (url.endsWith(QLatin1Char('/'))) {
        url.chop(1);
    }
    return url;
}

} // namespace

namespace AiServerConfig {

QString serverBaseUrl()
{
    const QString path = settingsFilePath();
    if (!path.isEmpty()) {
        const QString stored = stripTrailingSlashes(readStoredUrl(path));
        if (!stored.isEmpty()) {
            return stored;
        }
        // First-run import: adopt the URL of the AI Diffusion plugin.
        const QString legacy = stripTrailingSlashes(readStoredUrl(legacySettingsFilePath()));
        if (!legacy.isEmpty()) {
            saveServerBaseUrl(legacy);
            return legacy;
        }
    }
    return QStringLiteral("http://127.0.0.1:8188");
}

bool saveServerBaseUrl(const QString &rawUrl)
{
    const QString url = stripTrailingSlashes(rawUrl.trimmed());
    if (url.isEmpty()) {
        return false;
    }
    const QString path = settingsFilePath();
    if (path.isEmpty()) {
        return false;
    }
    const QFileInfo fileInfo(path);
    QDir().mkpath(fileInfo.absolutePath());

    QJsonObject object;
    object.insert(QStringLiteral("server_url"), url);
    QFile file(path);
    if (!file.open(QIODevice::WriteOnly | QIODevice::Truncate)) {
        return false;
    }
    file.write(QJsonDocument(object).toJson(QJsonDocument::Compact));
    return true;
}

bool promptServerUrl(QWidget *parent, QString *newUrlOut)
{
    bool ok = false;
    const QString text = QInputDialog::getText(parent,
                                               i18n("ComfyUI Server URL"),
                                               i18n("ComfyUI server URL (e.g. http://127.0.0.1:8188):"),
                                               QLineEdit::Normal,
                                               serverBaseUrl(),
                                               &ok);
    if (!ok || text.trimmed().isEmpty()) {
        return false;
    }
    if (!saveServerBaseUrl(text)) {
        return false;
    }
    if (newUrlOut) {
        *newUrlOut = serverBaseUrl();
    }
    return true;
}

} // namespace AiServerConfig