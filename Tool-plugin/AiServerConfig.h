/*
 *  SPDX-FileCopyrightText: 2026 metamountain <mail@metamountain.net>
 *  SPDX-License-Identifier: GPL-2.0-or-later
 */

#ifndef AI_SERVER_CONFIG_H_
#define AI_SERVER_CONFIG_H_

#include <QString>

class QWidget;

/**
 * Shared ComfyUI server URL configuration for the AI tools plugin.
 *
 * The URL is stored in %APPDATA%/krita/ai_tools_mm/settings.json as
 * {"server_url": "http://..."}. On first run, an existing URL from the
 * AI Diffusion plugin (%APPDATA%/krita/ai_diffusion/settings.json) is
 * imported automatically. Without any saved URL, the local default
 * http://127.0.0.1:8188 is used.
 */
namespace AiServerConfig {

/** The configured server base URL, without a trailing slash. */
QString serverBaseUrl();

/**
 * Trims rawUrl, strips trailing slashes and saves it as the server URL.
 * Returns false when the trimmed URL is empty or the file cannot be written.
 */
bool saveServerBaseUrl(const QString &rawUrl);

/**
 * Asks the user for a new server URL via QInputDialog. On accept with a
 * non-empty input the URL is saved and true is returned; newUrlOut (if
 * given) receives the saved URL.
 */
bool promptServerUrl(QWidget *parent, QString *newUrlOut = nullptr);

} // namespace AiServerConfig

#endif // AI_SERVER_CONFIG_H_