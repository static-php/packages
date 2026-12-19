<?php

declare(strict_types=1);

namespace staticphp\hook;

use Package\Target\php as PhpTarget;
use StaticPHP\Attribute\Package\BeforeStage;
use StaticPHP\Attribute\PatchDescription;
use StaticPHP\Exception\PatchException;
use StaticPHP\Package\TargetPackage;
use StaticPHP\Util\FileSystem;

final class BuildPhpSapis
{
    #[BeforeStage('php', [PhpTarget::class, 'makeForUnix'], 'php')]
    #[PatchDescription('Build the configured PHP SAPIs together in the first parallel make')]
    public function configureMake(TargetPackage $package, bool $bootstrap_cli = false): void
    {
        if ($bootstrap_cli) {
            return;
        }
        $source = $package->getSourceDir();
        $makefile = FileSystem::readFile($source . '/Makefile');
        $rule = 'cli: $(filter cgi fpm libphp.la,$(PHP_BINARIES) $(OVERALL_TARGET))';
        if (str_contains($makefile, $rule)) {
            return;
        }

        if (preg_match('/^LIBPHP_CFLAGS[ \t]*=[ \t]*-shared[ \t]*$/m', $makefile)) {
            // Each .lo builds a PIE object and a PIC sibling. Only libphp's PIC objects need initial-exec.
            $libtool = FileSystem::readFile($source . '/libtool');
            $libtool = str_replace('pic_flag=" -fPIC -DPIC"', 'pic_flag=" -fPIC -DPIC ${SPP_LIBPHP_PIC_FLAGS-}"', $libtool, $count);
            if ($count === 0) {
                throw new PatchException('libphp', 'Cannot locate the libtool PIC flags');
            }
            FileSystem::writeFile($source . '/libtool', $libtool);
            $rule .= "\n" . '$(PHP_GLOBAL_OBJS) $(PHP_SAPI_OBJS): private export SPP_LIBPHP_PIC_FLAGS := -ftls-model=initial-exec';
        }

        FileSystem::writeFile($source . '/Makefile', $makefile . "\n" . $rule . "\n");
    }
}
