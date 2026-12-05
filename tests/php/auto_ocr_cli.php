<?php
// Test helper: reads a published auto-OCR database with the APP's own classes (read-only use) and
// merges a row into an open record, to prove the Python output and the PHP reader agree.
// php auto_ocr_cli.php <app/src dir> <auto_ocr.sqlite> <barcode> <source> <open record JSON>
declare(strict_types=1);
set_error_handler(static function (int $n, string $m, string $f, int $l) { throw new ErrorException("$m at $f:$l"); });
[$_, $src, $db, $code, $source, $json] = $argv;
spl_autoload_register(static function (string $c) use ($src): void {
    if (str_starts_with($c, 'Tellidar\\')) {
        $f = $src . '/' . str_replace('\\', '/', substr($c, 9)) . '.php';
        if (is_file($f)) {
            require $f;
        }
    }
});
$ocr = Tellidar\Data\AutoOcrSource::open($db);
$rows = $ocr ? $ocr->find($code) : [];
$open = new Tellidar\Data\Product($code, $source, json_decode($json, true), 1);
$p = Tellidar\Data\AutoOcr::complete($open, $rows);
echo json_encode([
    'fields' => array_keys($rows),
    'merged' => $p ? $p->raw['_tl_auto_ocr']['fields'] : null,
    'has_ingredients' => $p ? $p->hasIngredients() : $open->hasIngredients(),
    'has_nutrition' => $p ? $p->hasNutrition() : $open->hasNutrition(),
    'ingredients' => $p ? $p->ingredients('en') : null,
], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
