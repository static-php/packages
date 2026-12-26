<?php

declare(strict_types=1);

namespace staticphp\hook;

use Package\Target\php as PhpTarget;
use StaticPHP\Attribute\Package\BeforeStage;
use StaticPHP\Package\PackageInstaller;
use StaticPHP\Util\Pgo\PgoTraining;
use Symfony\Component\Process\Process;

final class PhpPgo
{
    #[BeforeStage('php', [PhpTarget::class, 'instrumentPgo'], 'php')]
    public function reuseServer(PgoTraining $training): void
    {
        if ($dir = getenv('SPP_PATCH_COMPONENTS')) {
            $patch = json_decode(file_get_contents($dir . '/patch.json'), true, flags: JSON_THROW_ON_ERROR);
            // ReuseConsumerExtensions restores this server before training.
            if (isset($patch['components']['frankenphp'])) {
                $training->useFrankenphp(BUILD_ROOT_PATH . '/' . $patch['components']['frankenphp']);
            }
        }
    }

    #[BeforeStage('php', [PhpTarget::class, 'trainPgo'], 'php')]
    public function prepare(PgoTraining $training, PackageInstaller $installer): void
    {
        if (!in_array('hooks', $installer->getTargetPackage('php')->getBuildOption('pgo-train', []), true)) {
            return;
        }

        $dir = $training->dir . '/inputs';
        $version = implode('.', array_slice(explode('.', PhpTarget::getPHPVersion()), 0, 2));
        $command = [dirname(__DIR__, 2) . '/bin/prepare-pgo', $version, $dir];
        $workloads = ["homebrew:$dir/pgo_script.php"];
        if (isset($training->env['SPC_PGO_FRANKENPHP'])) {
            $workloads[] = 'hello';
            $modules = ['intl', 'pdo', 'pdo_sqlite'];
            if (array_all($modules, static fn ($name) => $installer->getPhpExtensionPackage($name)?->isSharedSkipped() === false)) {
                $training->loadExtensions($installer, $modules);
                $command[] = '--symfony';
                $workloads[] = "symfony:$dir/demo";
            }
        } elseif ($installer->isPackageResolved('php-embed')) {
            // Filtered package builds can include libphp without the Go server.
            $workloads[] = 'embed';
        }

        (new Process($command, env: $training->env, timeout: null))->mustRun();
        // Asset compilation also ran the instrumented CLI.
        $training->resetProfiles();
        $training->addWorkloads($workloads);
    }
}
