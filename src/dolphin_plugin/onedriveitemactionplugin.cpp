/*
 * KDE Dolphin Context Menu Plugin (KAbstractFileItemActionPlugin) for OneDrive for Linux.
 * Adds a "OneDrive" submenu to files and folders showing their live sync status and allowing
 * users to toggle "Always Keep on This Device (Full Sync)", "Free Up Space (On-Demand)",
 * "Force Sync / Refresh", and "Copy SharePoint / OneDrive Web Link".
 *
 * Never auto-activates D-Bus services (setAutoStartService(false)) so opening Dolphin or
 * right-clicking ordinary files never launches OneDrive unexpectedly.
 */

#include <KAbstractFileItemActionPlugin>
#include <KFileItem>
#include <KFileItemListProperties>
#include <KPluginFactory>

#include <QAction>
#include <QClipboard>
#include <QDBusConnection>
#include <QDBusConnectionInterface>
#include <QDBusMessage>
#include <QGuiApplication>
#include <QMenu>
#include <QUrl>
#include <QWidget>
#include <sys/xattr.h>

class OneDriveItemActionPlugin : public KAbstractFileItemActionPlugin
{
    Q_OBJECT

public:
    OneDriveItemActionPlugin(QObject *parent, const QVariantList &args)
        : KAbstractFileItemActionPlugin(parent)
    {
        Q_UNUSED(args);
    }

    ~OneDriveItemActionPlugin() override = default;

    static QString queryStatusForPath(const QString &localPath)
    {
        const QByteArray pathBytes = localPath.toUtf8();
        char statusBuf[128] = {0};
        ssize_t len = getxattr(pathBytes.constData(), "user.onedrive.status", statusBuf, sizeof(statusBuf) - 1);
        if (len > 0) {
            statusBuf[len] = '\0';
            return QString::fromUtf8(statusBuf);
        }
        return QStringLiteral("untracked");
    }

    static void callDaemonNoAutoStart(const QString &dbusMethod, const QStringList &paths)
    {
        auto bus = QDBusConnection::sessionBus();
        if (!bus.interface() || !bus.interface()->isServiceRegistered(QStringLiteral("org.onedrive.LinuxClient"))) {
            return;
        }
        for (const QString &p : paths) {
            QDBusMessage msg = QDBusMessage::createMethodCall(
                QStringLiteral("org.onedrive.LinuxClient"),
                QStringLiteral("/org/onedrive/LinuxClient"),
                QStringLiteral("org.onedrive.LinuxClient"),
                dbusMethod
            );
            msg.setAutoStartService(false);
            msg << p;
            bus.asyncCall(msg, 1000);
        }
    }

    QList<QAction *> actions(const KFileItemListProperties &fileItemInfos, QWidget *parentWidget) override
    {
        QStringList selectedPaths;
        for (const QUrl &url : fileItemInfos.urlList()) {
            if (url.isLocalFile()) {
                selectedPaths << url.toLocalFile();
            }
        }
        if (selectedPaths.isEmpty()) {
            return {};
        }

        const QString firstPath = selectedPaths.first();
        const QString status = queryStatusForPath(firstPath);
        if (status == QLatin1String("untracked") || status == QLatin1String("unknown")) {
            return {};
        }

        auto *rootAction = new QAction(
            QIcon::fromTheme(QStringLiteral("onedrive-cloud-blue"), QIcon::fromTheme(QStringLiteral("folder-cloud"))),
            QStringLiteral("OneDrive (%1)").arg(status),
            parentWidget
        );
        auto *submenu = new QMenu(parentWidget);

        auto *statusItem = submenu->addAction(QStringLiteral("Sync Status: %1").arg(status.toUpper()));
        statusItem->setEnabled(false);
        submenu->addSeparator();

        // 1. Always Keep on This Device (Full Sync)
        auto *pinAction = submenu->addAction(
            QIcon::fromTheme(QStringLiteral("onedrive-status-pinned"), QIcon::fromTheme(QStringLiteral("emblem-important"))),
            QStringLiteral("Always Keep on This Device (Full Sync)")
        );
        connect(pinAction, &QAction::triggered, this, [selectedPaths]() {
            callDaemonNoAutoStart(QStringLiteral("PinPath"), selectedPaths);
        });

        // 2. Free Up Space (Online-Only On-Demand)
        auto *dehydrateAction = submenu->addAction(
            QIcon::fromTheme(QStringLiteral("onedrive-status-online-only"), QIcon::fromTheme(QStringLiteral("folder-cloud"))),
            QStringLiteral("Free Up Space (On-Demand Online-Only)")
        );
        connect(dehydrateAction, &QAction::triggered, this, [selectedPaths]() {
            callDaemonNoAutoStart(QStringLiteral("DehydratePath"), selectedPaths);
        });

        // 3. Force Refresh / Sync Now
        auto *refreshAction = submenu->addAction(
            QIcon::fromTheme(QStringLiteral("onedrive-status-syncing"), QIcon::fromTheme(QStringLiteral("view-refresh"))),
            QStringLiteral("Sync / Refresh Folder Now")
        );
        connect(refreshAction, &QAction::triggered, this, [selectedPaths]() {
            callDaemonNoAutoStart(QStringLiteral("RefreshPath"), selectedPaths);
        });

        // 4. Copy Web Link
        submenu->addSeparator();
        auto *copyLinkAction = submenu->addAction(
            QIcon::fromTheme(QStringLiteral("edit-copy")),
            QStringLiteral("Copy OneDrive / SharePoint Web Link")
        );
        connect(copyLinkAction, &QAction::triggered, this, [firstPath]() {
            QByteArray pathBytes = firstPath.toUtf8();
            char urlBuf[2048] = {0};
            ssize_t len = getxattr(pathBytes.constData(), "user.onedrive.web_url", urlBuf, sizeof(urlBuf) - 1);
            if (len > 0) {
                urlBuf[len] = '\0';
                const QString webUrl = QString::fromUtf8(urlBuf);
                if (!webUrl.isEmpty() && QGuiApplication::clipboard()) {
                    QGuiApplication::clipboard()->setText(webUrl);
                }
            }
        });

        rootAction->setMenu(submenu);
        return {rootAction};
    }
};

K_PLUGIN_CLASS_WITH_JSON(OneDriveItemActionPlugin, "onedriveitemactionplugin.json")

#include "onedriveitemactionplugin.moc"
