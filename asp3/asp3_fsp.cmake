#
#  TOPPERS/ASP3 Core ＋ Renesas FSP 協調動作ヘルパ
#
#  アプリ（ek_ra*/sample）の CMakeLists.txt から include する．役割：
#   - ASP3_TARGET → ASP3_TARGET_DIR（FSPターゲット依存部）の解決
#   - ASP3_CORE_DIR（純カーネル submodule）／ASP3_ROOT_DIR の設定
#   - asp3_set_fsp_options()：FSP協調に要る設定（現状なし＝Pico の --wrap 相当は不要）
#   - asp3_fsp_setup_coverage()：実機カバレッジ計測ビルド（ASP3_COVERAGE=ON のときのみ）
#
#  カーネル本体・共通arch・cfgエンジンは asp3_core サブモジュール（ASP3_CORE_DIR）側，
#  FSP固有のチップ依存部（arch/arm_m_gcc/{ra6m5_fsp,ra8m2_fsp}）とターゲット依存部
#  （target/{ek_ra6m5,ek_ra8m2}）は本リポジトリ側に置く（ASP3_TARGET_DIR で供給）．
#  経緯：asp3/asp3_core/docs/dev/fsp-integration.md
#

#  このファイルの場所＝本リポジトリの asp3/ ディレクトリ
set(ASP3_FSP_DIR ${CMAKE_CURRENT_LIST_DIR})

#  純カーネル（submodule）
set(ASP3_CORE_DIR ${CMAKE_CURRENT_LIST_DIR}/asp3_core)

#  ASP3カーネルソースのルート＝submodule．asp3_add_syssvc() 等のヘルパは
#  呼び出し側スコープの ASP3_ROOT_DIR を参照するため，親スコープでも設定しておく
#  （add_subdirectory(asp3_core) の子スコープ値は親へ伝播しないため）．
set(ASP3_ROOT_DIR ${ASP3_CORE_DIR})

#  FSPターゲット依存部（target.cmake）を asp3_core へ供給（本リポジトリ側）．
#  asp3_core.cmake は未定義時のみ既定値で埋めるため，ここで先に設定する．
if(NOT DEFINED ASP3_TARGET)
    set(ASP3_TARGET ek_ra6m5)
endif()
set(ASP3_TARGET_DIR ${CMAKE_CURRENT_LIST_DIR}/target/${ASP3_TARGET})

#  FSPのチップ内蔵シリアル（chip_serial.c）は使わず，SIOは target_serial.c が供給
set(TOPPERS_OMIT_CHIP_SERIAL true)

function(asp3_set_fsp_options TARGET)
    #  FSP協調に追加設定が要る場合はここに（現状なし）．
    #  pico-sdk の irq_* --wrap に相当する割込み奪取は FSP では不要．
endfunction()

#
#  実機カバレッジ計測（clang ソースベースカバレッジ）
#
#  -DASP3_COVERAGE=ON で，カーネル・FSP・アプリを計測コード付きでビルドする．
#  -DASP3_COVERAGE_MCDC=ON を足すと MC/DC 用の計測も入る．
#  既定（OFF）では何も変えない．取得手順は asp3/coverage/README.md．
#
#  呼び出し位置：include(asp3_fsp.cmake) の後，add_subdirectory(${ASP3_CORE_DIR}) の前．
#   - add_compile_options()：以降に作られるターゲット（asp3 ライブラリ等）へ効かせる
#   - target_compile_options()：既に作られている最終 ELF ターゲットへ効かせる
#   - 追加リンカスクリプトは最終 ELF にだけ渡す（cfg1_out 等のリンクには
#     INSERT 先の FSP セクションが無く，渡すとリンクエラーになる）
#
option(ASP3_COVERAGE "Build with clang source-based coverage instrumentation" OFF)
option(ASP3_COVERAGE_MCDC "Add MC/DC instrumentation (requires ASP3_COVERAGE)" OFF)

function(asp3_fsp_setup_coverage TARGET)
    if(NOT ASP3_COVERAGE)
        if(ASP3_COVERAGE_MCDC)
            message(FATAL_ERROR "ASP3_COVERAGE_MCDC requires ASP3_COVERAGE=ON")
        endif()
        return()
    endif()
    if(NOT CMAKE_C_COMPILER_ID MATCHES "Clang")
        message(FATAL_ERROR "ASP3_COVERAGE requires clang (found ${CMAKE_C_COMPILER_ID})")
    endif()

    set(_cov_flags -fprofile-instr-generate -fcoverage-mapping)
    if(ASP3_COVERAGE_MCDC)
        list(APPEND _cov_flags -fcoverage-mcdc)
    endif()
    foreach(_flag IN LISTS _cov_flags)
        add_compile_options($<$<COMPILE_LANGUAGE:C,CXX>:${_flag}>)
        target_compile_options(${TARGET} PRIVATE $<$<COMPILE_LANGUAGE:C,CXX>:${_flag}>)
    endforeach()

    #  SHELL: は CMake によるオプションの重複除去（"-T" が消える）を避けるため
    target_link_options(${TARGET} PRIVATE
        "SHELL:-T ${ASP3_FSP_DIR}/coverage/coverage_sections.lld")
    message(STATUS "ASP3 coverage instrumentation enabled: ${_cov_flags}")
endfunction()
