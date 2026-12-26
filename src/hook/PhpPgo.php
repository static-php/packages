<?php

declare(strict_types=1);

namespace staticphp\hook;

use Package\Target\php as PhpTarget;
use StaticPHP\Attribute\Package\AfterStage;
use StaticPHP\Attribute\Package\BeforeStage;
use StaticPHP\DI\ApplicationContext;
use StaticPHP\Package\PackageInstaller;
use StaticPHP\Util\InteractiveTerm;
use StaticPHP\Util\Pgo\PgoTraining;
use Symfony\Component\Console\Output\OutputInterface;
use Symfony\Component\Process\Process;

final class PhpPgo
{
    public const MODULES = ['intl', 'pdo', 'pdo_sqlite'];

    #[BeforeStage('php', [PhpTarget::class, 'instrumentPgo'], 'php')]
    public function instrument(PgoTraining $training): void
    {
        InteractiveTerm::info('PGO 1/3 - Building instrumented PHP');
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
        $symfony = getenv('SPP_PGO_SYMFONY') === '1';
        InteractiveTerm::info('PGO 2/3 - Preparing ' . ($symfony ? 'Symfony Demo and ' : '') . 'Homebrew' .
            ($training->env['SPC_PGO_JIT'] === '1' ? ' with tracing JIT' : ''));
        $command = [dirname(__DIR__, 2) . '/bin/prepare-pgo', $version, $dir];
        if ($symfony) {
            $this->loadSymfonyModules($training, $installer);
            $command[] = '--symfony';
        }
        (new Process($command, env: $training->env, timeout: null))->mustRun();
        // Asset compilation also ran the instrumented CLI.
        $training->resetProfiles();
        $training->addWorkloads(["homebrew:$dir/pgo_script.php"]);
        InteractiveTerm::info('PGO workloads include Zend and Homebrew on the CLI');
        if ($installer->isPackageResolved('php-fpm')) {
            // FPM and CLI link the same PHP core objects.
            $training->addWorkloads(["script:$dir/embed.php"]);
            InteractiveTerm::info('PGO training the PHP core for FPM with Symfony Demo via CLI');
        }
        if (isset($training->env['SPC_PGO_FRANKENPHP'])) {
            $training->addWorkloads(['hello', "symfony:$dir/demo"]);
        } elseif ($installer->isPackageResolved('php-embed')) {
            // Reuse the embed executable built by SPC for the Zend benchmark.
            $training->addWorkloads(['embed', "exec:$dir/symfony-embed"]);
            InteractiveTerm::info('PGO training shared libphp with Symfony Demo via embed');
        }

        // Surface SPC's per-workload and per-mode progress only while training.
        if (ApplicationContext::get(OutputInterface::class)?->getVerbosity() === OutputInterface::VERBOSITY_NORMAL) {
            logger()->setLevel('info');
        }
    }

    #[AfterStage('php', [PhpTarget::class, 'trainPgo'], 'php')]
    public function trained(): void
    {
        if (ApplicationContext::get(OutputInterface::class)?->getVerbosity() === OutputInterface::VERBOSITY_NORMAL) {
            logger()->setLevel('warning');
        }
        InteractiveTerm::success('PGO training completed');
        InteractiveTerm::info('PGO 3/3 - Validating profiles and rebuilding PHP');
    }

    private function loadSymfonyModules(PgoTraining $training, PackageInstaller $installer): void
    {
        $cache = getenv('SPP_PGO_MODULES');
        foreach (self::MODULES as $name) {
            $extension = $installer->getPhpExtensionPackage($name);
            if ($extension !== null && !$extension->isSharedSkipped()) {
                $training->loadExtensions($installer, [$name]);
                continue;
            }
            if (!$cache || !is_file("$cache/$name.so")) {
                throw new \RuntimeException("Symfony Demo PGO requires $name");
            }
            if (file_put_contents($training->env['PHPRC'], "extension=\"$cache/$name.so\"\n", FILE_APPEND) === false) {
                throw new \RuntimeException("Could not enable cached $name for PGO");
            }
        }
    }
}
