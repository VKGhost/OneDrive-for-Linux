/*
 * KDE Dolphin Overlay Icon Plugin (KOverlayIconPlugin) for OneDrive for Linux.
 * Displays real-time sync status badges on files and folders in OneDrive and linked SharePoint sites:
 *  - onedrive-status-pinned      (Always Keep on This Device / Full Sync)
 *  - onedrive-status-hydrated    (Locally Cached On-Demand File)
 *  - onedrive-status-synced      (Synced Folder)
 *  - onedrive-status-online-only (Cloud-Only Placeholder)
 *  - onedrive-status-syncing     (Currently Uploading / Downloading)
 *  - onedrive-status-error       (Sync Error)
 *  - onedrive-sharepoint-shortcut (Embedded SharePoint Cross-Site Link)
 *
 * Uses fast kernel extended attributes (getxattr) exclusively during getOverlays() so it
 * never blocks Dolphin and never triggers D-Bus service auto-activation.
 */

#include <KOverlayIconPlugin>
#include <KPluginFactory>

#include <QDBusConnection>
#include <QStringList>
#include <QUrl>
#include <sys/xattr.h>

class OneDriveOverlayPlugin : public KOverlayIconPlugin
{
    Q_OBJECT
    Q_PLUGIN_METADATA(IID "org.kde.overlayicon.onedrive" FILE "onedriveoverlayplugin.json")

public:
    explicit OneDriveOverlayPlugin(QObject *parent = nullptr)
        : KOverlayIconPlugin(parent)
    {
        // Listen passively for live StatusChanged signals when the daemon is running
        QDBusConnection::sessionBus().connect(
            QStringLiteral("org.onedrive.LinuxClient"),
            QStringLiteral("/org/onedrive/LinuxClient"),
            QStringLiteral("org.onedrive.LinuxClient"),
            QStringLiteral("StatusChanged"),
            this,
            SLOT(onDaemonStatusChanged(QString, QString, QStringList))
        );
    }

    ~OneDriveOverlayPlugin() override = default;

    static QStringList statusToIconNames(const QString &status, bool isSharePoint)
    {
        QStringList icons;
        if (status == QLatin1String("pinned")) {
            icons << QStringLiteral("onedrive-status-pinned") << QStringLiteral("folder-cloud");
        } else if (status == QLatin1String("hydrated") || status == QLatin1String("synced")) {
            icons << QStringLiteral("onedrive-status-synced") << QStringLiteral("folder-cloud");
        } else if (status == QLatin1String("online-only")) {
            icons << QStringLiteral("onedrive-status-online-only") << QStringLiteral("folder-cloud");
        } else if (status == QLatin1String("syncing")) {
            icons << QStringLiteral("onedrive-status-syncing") << QStringLiteral("emblem-synchronized");
        } else if (status == QLatin1String("error")) {
            icons << QStringLiteral("onedrive-status-error") << QStringLiteral("emblem-error");
        }
        if (isSharePoint) {
            icons << QStringLiteral("onedrive-sharepoint-shortcut") << QStringLiteral("emblem-symbolic-link");
        }
        return icons;
    }

    QStringList getOverlays(const QUrl &item) override
    {
        if (!item.isLocalFile()) {
            return {};
        }
        const QString localPath = item.toLocalFile();
        const QByteArray pathBytes = localPath.toUtf8();

        // Fast non-blocking path: read extended attributes directly from FUSE mount or synced directory
        char statusBuf[128] = {0};
        ssize_t statusLen = getxattr(pathBytes.constData(), "user.onedrive.status", statusBuf, sizeof(statusBuf) - 1);
        if (statusLen > 0) {
            statusBuf[statusLen] = '\0';
            const QString status = QString::fromUtf8(statusBuf);

            char spBuf[16] = {0};
            ssize_t spLen = getxattr(pathBytes.constData(), "user.onedrive.is_sharepoint", spBuf, sizeof(spBuf) - 1);
            bool isSharePoint = (spLen > 0 && spBuf[0] == '1');

            return statusToIconNames(status, isSharePoint);
        }

        return {};
    }

private Q_SLOTS:
    void onDaemonStatusChanged(const QString &path, const QString &status, const QStringList &overlays)
    {
        Q_UNUSED(status);
        Q_EMIT overlaysChanged(QUrl::fromLocalFile(path), overlays);
    }
};

#include "onedriveoverlayplugin.moc"
